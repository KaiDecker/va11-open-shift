"""Bridge adapter that exposes persistent Agent world events as safe scenes."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import local_dialogue, narrative, scene_dialogue
from .bridge import (
    BridgeError,
    OrderResolution,
    SPEAKER_PORTRAITS,
    SceneLine,
    ScenePackage,
)
from .byok import BYOKBudgetExceeded, BYOKError
from .event_schedule import (
    LLM_PUBLIC_EVENT_VERSION,
    SCHEDULED_PUBLIC_EVENT_VERSION,
    _SCHEDULED_PUBLIC_EVENTS,
    select_scheduled_public_event,
)
from .diagnostics import emit_dialogue_transcript, emit_timing, monotonic_seconds
from .drinks import (
    AlcoholRequirement,
    DrinkOrder,
    DrinkSubmission,
    ServiceCategory,
    ServiceResult,
    daily_order_for_customer,
    evaluate_service,
    service_income,
)
from .engine import SimulationEngine
from .models import DAY_MINUTES
from .narrative import NarrativePerspective as NarrativePerspective
from .providers import ModelProvider, MockProvider
from .scenario import create_demo_world
from .store import WorldStore, story_day_for_scene
from .world_events import (
    CODE_OWNED_DAY_ONE_EVENTS,
    CityEventChainStage,
    PublicWorldEvent,
    character_story_arcs_for_day,
    character_story_event,
    city_event_chain_stages_through_day,
    tablet_chain_stage_item,
    tablet_feed_item,
    validate_public_world_event_candidates,
)
from .story_graph import (
    DAILY_STORY_GRAPH_VERSION,
    MAX_DAILY_CUSTOMERS,
    DailyStoryGraph,
    StoryGraphNode,
    StoryNodeKind,
)


_NON_NARRATIVE_EVENTS = {
    "action_rejected",
    "agent_dialogue_completed",
    "dialogue_provider_error",
    "dialogue_provider_fallback",
    "dialogue_validation_fallback",
    "dialogue_transcript",
    "drink_served",
    "player_scene_ack",
    "provider_error",
}
# Only events with a user-facing social or public-world meaning may become
# customer scenes.  Engine bookkeeping and lifecycle events are intentionally
# excluded even when they happen to have an actor and target.
_NARRATIVE_EVENT_TYPES = frozenset(
    {
        "public_world_event",
        "city_event_chain_stage",
        "character_story_stage",
        "worked",
        "rested",
        "travelled",
        "message_sent",
        "talked",
        "bar_visited",
        "invitation_created",
        "invitation_kept",
        "invitation_declined",
        "promise_made",
        "promise_fulfilled",
        "promise_broken",
        "story_arc_resolved",
        "goal_completed",
    }
)
_SHIFT_PHASE_PLAYING = "playing"
_SHIFT_PHASE_SAVE_REQUIRED = "save_required"


class WorldSceneService:
    """Turn authoritative world events into bounded GameMaker scene packages.

    World advancement is committed before external dialogue calls begin. The
    pending request record prevents a retry from advancing the world twice,
    while the final serialized scene makes replay free of additional API calls.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        provider_factory: Callable[[], ModelProvider] | None = None,
        error_reporter: Callable[[str, Exception], None] | None = None,
        seed: int = 7,
        advance_minutes: int = DAY_MINUTES,
        daily_story_mode: bool = False,
        prefetch_days: int = 0,
        experience_mode: str = "agent",
        allow_provider_fallback: bool = True,
    ) -> None:
        if advance_minutes < 0 or advance_minutes > 30 * DAY_MINUTES:
            raise ValueError("advance_minutes must be between 0 and 43200")
        if prefetch_days not in {0, 1}:
            raise ValueError("prefetch_days must be 0 or 1")
        if experience_mode not in {"local", "agent"}:
            raise ValueError("experience_mode must be local or agent")
        self.db_path = Path(db_path)
        self.provider_factory = (
            MockProvider if experience_mode == "local" else provider_factory or MockProvider
        )
        self.error_reporter = error_reporter
        self.seed = seed
        self.advance_minutes = advance_minutes
        self.daily_story_mode = daily_story_mode
        self.prefetch_days = prefetch_days
        self.experience_mode = experience_mode
        self.allow_provider_fallback = allow_provider_fallback
        self._dialogue = scene_dialogue.SceneDialogue(experience_mode, self._report_error)
        self._lock = threading.RLock()
        # Only provider-backed builds serialize behind network I/O. Scene
        # requests and the worker registry must never take that lock.
        self._provider_generation_lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._generation_threads: dict[int, threading.Thread] = {}
        self._generation_cancel_reports: set[int] = set()

    def _story_graph_version(self) -> str:
        """Keep local and Agent dialogue graphs isolated in the same save."""

        return (
            f"{DAILY_STORY_GRAPH_VERSION}_local"
            if self.experience_mode == "local"
            else DAILY_STORY_GRAPH_VERSION
        )

    def _materialized_scene_key(self, scene_id: str) -> str:
        if self.experience_mode == "local":
            return f"story_materialized_scene:{self._story_graph_version()}:{scene_id}"
        return f"story_materialized_scene:{scene_id}"

    def _report_error(self, operation: str, error: Exception) -> None:
        if self.error_reporter is None:
            return
        try:
            self.error_reporter(operation, error)
        except Exception:
            pass

    _story_day_for_scene = staticmethod(story_day_for_scene)

    def _engine(
        self, store: WorldStore, provider: ModelProvider
    ) -> SimulationEngine:
        return create_demo_world(store, provider, seed=self.seed)

    @staticmethod
    def _record_scene_validation_fallback(
        store: WorldStore,
        *,
        scene_id: str,
        source_event_id: int,
        story_day: int,
        reason: str,
    ) -> None:
        """Persist only safe metadata when generated dialogue is rejected."""

        store.append_event(
            store.current_tick,
            "dialogue_validation_fallback",
            None,
            payload={
                "scene_id": scene_id,
                "reason": reason,
                "source_event_id": source_event_id,
                "story_day": story_day,
            },
        )

    def publish_public_world_event(self, event: PublicWorldEvent) -> int:
        """Persist one event idempotently for both dialogue and tablet use."""

        payload_json = json.dumps(
            event.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        with self._lock, WorldStore(self.db_path) as store:
            meta_key = f"public_world_event:{event.event_key}"
            prior = store.get_meta(meta_key)
            if prior is not None:
                record = json.loads(prior)
                if record.get("payload") != payload_json:
                    raise BridgeError(
                        409,
                        "world_event_conflict",
                        "world event key was already used with different content",
                    )
                return int(record["event_id"])
            with store.transaction():
                event_id = store.append_event(
                    store.current_tick,
                    "public_world_event",
                    event.affected_agents[0] if event.affected_agents else None,
                    event.affected_agents[1] if len(event.affected_agents) > 1 else None,
                    payload=event.to_dict(),
                )
                store.set_meta(
                    meta_key,
                    json.dumps(
                        {"event_id": event_id, "payload": payload_json},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            return event_id

    def _world_event_generation_context(
        self, store: WorldStore, day: int
    ) -> dict[str, Any]:
        """Build a small, non-secret observation for an optional provider."""

        recent: list[dict[str, Any]] = []
        for record in store.list_events()[-16:]:
            if record.get("event_type") not in {"public_world_event", "character_story_stage"}:
                continue
            payload = record.get("payload")
            if not isinstance(payload, Mapping):
                continue
            item = {
                key: payload[key]
                for key in ("event_key", "category", "status", "headline", "summary", "affected_agents")
                if key in payload
            }
            if item:
                recent.append(item)
        return {
            "day": day,
            "world_seed": int(
                store.get_meta("world_seed", str(self.seed)) or self.seed
            ),
            "allowed_categories": sorted(
                {"city", "security", "technology", "health", "culture", "economy", "local"}
            ),
            "allowed_agents": list(narrative.AGENT_IDS),
            "recent_events": recent[-8:],
        }

    def _ensure_llm_public_event(
        self,
        store: WorldStore,
        day: int,
        provider: Any,
    ) -> bool:
        """Try one provider proposal and atomically persist its selection.

        Returns ``True`` only when an LLM candidate set is already persisted
        or was accepted now.  Every failure is intentionally converted to a
        caller-visible timing record and ``False`` so the code-owned pool can
        keep the day playable.
        """

        method = getattr(provider, "generate_world_event_candidates", None)
        if not callable(method):
            method = getattr(provider, "generate_public_world_event_candidates", None)
        if not callable(method):
            return False
        attempt_key = f"llm_public_event_attempt:{day}"
        prior_attempt = store.get_meta(attempt_key)
        if prior_attempt is not None:
            try:
                attempt = json.loads(prior_attempt)
                if isinstance(attempt, Mapping):
                    if attempt.get("status") == "fallback":
                        return False
                    if attempt.get("status") == "accepted":
                        return True
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        selection_key = f"llm_public_event_selection:{day}"
        candidates_key = f"llm_public_event_candidates:{day}"
        selection_payload = store.get_meta(selection_key)
        if selection_payload is not None:
            try:
                selection = json.loads(selection_payload)
                if isinstance(selection, Mapping) and selection.get("event_id"):
                    return True
            except (TypeError, ValueError, json.JSONDecodeError):
                pass

        started = monotonic_seconds()
        emit_timing("world_event_generation_start", day=day)
        try:
            raw = method(day, self._world_event_generation_context(store, day))
            candidates = validate_public_world_event_candidates(raw)
            existing_keys = {
                str(event.get("payload", {}).get("event_key"))
                for event in store.list_events()
                if event.get("event_type") == "public_world_event"
                and isinstance(event.get("payload"), Mapping)
            }
            if any(event.event_key in existing_keys for event in candidates):
                raise ValueError("world event candidate key was already persisted")
            raw_seed = store.get_meta("world_seed")
            world_seed = int(raw_seed) if raw_seed is not None else int(self.seed)
            digest = hashlib.blake2b(
                f"{world_seed}:{day}:{LLM_PUBLIC_EVENT_VERSION}".encode(),
                digest_size=8,
            ).digest()
            selected = candidates[int.from_bytes(digest, "big") % len(candidates)]
            candidates_record = {
                "day": day,
                "seed": world_seed,
                "version": LLM_PUBLIC_EVENT_VERSION,
                "candidates": [event.to_dict() for event in candidates],
                "selected_event_key": selected.event_key,
            }
            with store.transaction():
                # A concurrent retry may have completed while the provider
                # request was in flight; retain that durable result.
                prior = store.get_meta(selection_key)
                if prior is not None:
                    return True
                # Foreground play can select the local event or finish the
                # skeleton while the network request is in flight.
                if store.get_meta(f"scheduled_public_event_selection:{day}") is not None:
                    return False
                record = store.get_daily_story_graph(day, self._story_graph_version())
                if record is not None and record["status"] == "ready":
                    return False
                if raw_seed is None:
                    store.set_meta("world_seed", str(world_seed))
                event_id = store.append_event(
                    store.current_tick,
                    "public_world_event",
                    selected.affected_agents[0] if selected.affected_agents else None,
                    selected.affected_agents[1] if len(selected.affected_agents) > 1 else None,
                    payload=selected.to_dict(),
                )
                store.set_meta(
                    candidates_key,
                    json.dumps(candidates_record, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                )
                store.set_meta(
                    selection_key,
                    json.dumps(
                        {
                            "day": day,
                            "event_id": event_id,
                            "event_key": selected.event_key,
                            "seed": world_seed,
                            "version": LLM_PUBLIC_EVENT_VERSION,
                        },
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
                store.set_meta(
                    attempt_key,
                    json.dumps(
                        {"day": day, "status": "accepted", "version": LLM_PUBLIC_EVENT_VERSION},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            emit_timing(
                "world_event_generation_end",
                day=day,
                candidate_count=len(candidates),
                selected_event_key=selected.event_key,
                elapsed_ms=round((monotonic_seconds() - started) * 1000),
            )
            return True
        except Exception as exc:
            # Provider errors are intentionally reduced to a type-only
            # diagnostic. Do not write model text, prompts, or secrets into
            # timing.log or SQLite metadata.
            emit_timing(
                "world_event_generation_error",
                day=day,
                elapsed_ms=round((monotonic_seconds() - started) * 1000),
                error_type=type(exc).__name__,
            )
            emit_timing(
                "world_event_generation_fallback",
                day=day,
                error_type=type(exc).__name__,
            )
            # A failed attempt is a durable decision for this day.  This
            # prevents repeated room refreshes from spending another API call
            # while preserving the deterministic code-owned fallback.
            with store.transaction():
                store.set_meta(
                    attempt_key,
                    json.dumps(
                        {
                            "day": day,
                            "status": "fallback",
                            "error_type": type(exc).__name__,
                            "version": LLM_PUBLIC_EVENT_VERSION,
                        },
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            self._report_error("world event candidate generation", exc)
            return False

    def _ensure_scheduled_public_event(
        self,
        store: WorldStore,
        provider: Any | None = None,
        *,
        day: int | None = None,
    ) -> None:
        """Materialize one reproducibly selected public event for the day.

        The catalogue is deliberately code-owned: model output can discuss an
        event but cannot invent or persist one.  A selection receipt and an
        event receipt make retries and repeated scene opens idempotent.  The
        legacy event receipt check keeps databases created before candidate
        selection from acquiring a second event for the same day.
        """

        if day is None:
            day = int(store.get_meta("current_story_day", "1") or 1)
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise ValueError("day must be a positive integer")
        # LLM candidates are optional.  A persisted selection always wins on
        # retries, including calls made later by the provider-free skeleton.
        if store.get_meta(f"llm_public_event_selection:{day}") is not None:
            return
        selection_key = f"scheduled_public_event_selection:{day}"
        if (
            provider is not None
            and store.get_meta(selection_key) is None
            and self._ensure_llm_public_event(store, day, provider)
        ):
            return
        candidates = _SCHEDULED_PUBLIC_EVENTS.get(day, ())
        if not candidates:
            return

        # A phase-26 database has an event-specific receipt but no selection
        # receipt.  Preserve any already-materialized event during upgrade.
        # This check also prevents a partial/interrupted write from creating a
        # second candidate if the selection receipt and event receipt diverge.
        selected = next(
            (
                event
                for event in candidates
                if store.get_meta(f"scheduled_public_event:{event.event_key}")
                is not None
            ),
            None,
        )
        if selected is None:
            selection_payload = store.get_meta(selection_key)
            if selection_payload is not None:
                try:
                    selection = json.loads(selection_payload)
                except (TypeError, ValueError, json.JSONDecodeError):
                    selection = None
                if isinstance(selection, Mapping):
                    event_key = selection.get("event_key")
                    selected = next(
                        (event for event in candidates if event.event_key == event_key),
                        None,
                    )

        raw_seed = store.get_meta("world_seed")
        world_seed = int(raw_seed) if raw_seed is not None else int(self.seed)
        if selected is None:
            selected = select_scheduled_public_event(day, world_seed)
        if selected is None:
            return

        receipt_key = f"scheduled_public_event:{selected.event_key}"
        selection_record = {
            "day": day,
            "event_key": selected.event_key,
            "seed": world_seed,
            "version": SCHEDULED_PUBLIC_EVENT_VERSION,
        }
        with store.transaction():
            if store.get_meta(f"llm_public_event_selection:{day}") is not None:
                return
            # Establish the seed before the engine is constructed.  This also
            # makes a first preparation independent of a later service retry.
            if raw_seed is None:
                store.set_meta("world_seed", str(world_seed))
            if store.get_meta(selection_key) is None:
                store.set_meta(
                    selection_key,
                    json.dumps(selection_record, separators=(",", ":"), sort_keys=True),
                )
            if store.get_meta(receipt_key) is not None:
                return
            event_id = store.append_event(
                store.current_tick,
                "public_world_event",
                selected.affected_agents[0] if selected.affected_agents else None,
                selected.affected_agents[1] if len(selected.affected_agents) > 1 else None,
                payload=selected.to_dict(),
            )
            store.set_meta(
                receipt_key,
                json.dumps(
                    {"event_id": event_id, "event_key": selected.event_key},
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )

    @staticmethod
    def _ensure_city_event_chain(store: WorldStore, day: int) -> None:
        """Materialize each rule-owned lifecycle stage once, without provider calls."""

        for stage in city_event_chain_stages_through_day(day):
            receipt_key = f"city_event_chain_stage:{stage.chain_id}:{stage.stage_day}"
            if store.get_meta(receipt_key) is not None:
                continue
            with store.transaction():
                if store.get_meta(receipt_key) is not None:
                    continue
                payload = stage.to_dict()
                event_id = store.append_event(
                    store.current_tick,
                    "city_event_chain_stage",
                    stage.affected_agents[0],
                    stage.affected_agents[1] if len(stage.affected_agents) > 1 else None,
                    payload=payload,
                )
                store.set_meta(
                    receipt_key,
                    json.dumps(
                        {"event_id": event_id, "chain_id": stage.chain_id, "stage_day": stage.stage_day},
                        separators=(",", ":"), sort_keys=True,
                    ),
                )

    @staticmethod
    def _ensure_character_story_events(store: WorldStore, day: int) -> None:
        """Materialize one stage of each canon arc, once per arc and day.

        The ledger is the durable hand-off between the simulation and the
        dialogue layer.  Storing the stage as an ordinary event keeps retries,
        graph generation, and later transcript inspection deterministic.
        """

        for arc, stage in character_story_arcs_for_day(day):
            receipt_key = f"character_story_stage:{arc.arc_id}:{stage.day}"
            if store.get_meta(receipt_key) is not None:
                continue
            payload = character_story_event(arc, stage)
            with store.transaction():
                if store.get_meta(receipt_key) is not None:
                    continue
                event_id = store.append_event(
                    store.current_tick,
                    "character_story_stage",
                    arc.owner_id,
                    arc.counterpart_id,
                    payload=payload,
                )
                store.set_meta(
                    receipt_key,
                    json.dumps(
                        {"event_id": event_id, "arc_id": arc.arc_id, "stage_day": stage.day},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )

    @staticmethod
    def _ensure_day_one_public_events(store: WorldStore, day: int) -> None:
        """Materialize the bounded Day 1 canon exactly once.

        The simulation bootstrap also emits internal story-arc events. Those
        are useful for continuity but are not customer-story source material;
        persist the three code-owned public headlines before selecting sources.
        """

        if day != 1:
            return
        for event in CODE_OWNED_DAY_ONE_EVENTS:
            receipt_key = f"day_one_public_event:{event.event_key}"
            if store.get_meta(receipt_key) is not None:
                continue
            with store.transaction():
                # Re-check inside the transaction so a retry cannot append a
                # duplicate receipt after an interrupted preparation.
                if store.get_meta(receipt_key) is not None:
                    continue
                event_id = store.append_event(
                    store.current_tick,
                    "public_world_event",
                    event.affected_agents[0] if event.affected_agents else None,
                    event.affected_agents[1] if len(event.affected_agents) > 1 else None,
                    payload=event.to_dict(),
                )
                store.set_meta(
                    receipt_key,
                    json.dumps(
                        {"event_id": event_id, "event_key": event.event_key},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )

    def tablet_feed(self, request: Mapping[str, Any]) -> dict[str, Any]:
        raw_limit = request.get("limit", 5)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 8:
            raise ValueError("tablet feed limit must be between 1 and 8")
        with self._lock, WorldStore(self.db_path) as store:
            day = int(store.get_meta("current_story_day", "1") or 1)
            public_events = [
                event
                for event in store.list_events()
                if event["event_type"] == "public_world_event"
            ]
            chain_events = [
                event for event in store.list_events()
                if event["event_type"] == "city_event_chain_stage"
            ]
            items = []
            seen_keys: set[str] = set()
            seen_content: set[tuple[str, str]] = set()
            if day == 1 and not public_events:
                for index, event in enumerate(CODE_OWNED_DAY_ONE_EVENTS, start=1):
                    items.append(tablet_feed_item(1000000 + index, 0, event))
                    seen_keys.add(event.event_key)
                    seen_content.add((event.headline, event.summary))
                    if len(items) == raw_limit:
                        break
            for record in reversed(public_events):
                if len(items) >= raw_limit:
                    break
                payload = record["payload"]
                if not isinstance(payload, Mapping):
                    raise ValueError("persisted public world event was invalid")
                event = PublicWorldEvent.from_dict(payload)
                content_key = (event.headline, event.summary)
                if event.event_key in seen_keys or content_key in seen_content:
                    continue
                items.append(tablet_feed_item(record["event_id"], record["tick"], event))
                seen_keys.add(event.event_key)
                seen_content.add(content_key)
                if len(items) == raw_limit:
                    break
            for record in reversed(chain_events):
                if len(items) >= raw_limit:
                    break
                payload = record["payload"]
                if not isinstance(payload, Mapping):
                    raise ValueError("persisted city event chain stage was invalid")
                stage = CityEventChainStage(
                    str(payload["chain_id"]), int(payload["stage_day"]),
                    str(payload["lifecycle"]), str(payload["status"]),
                    str(payload["headline"]), str(payload["summary"]),
                    tuple(payload["affected_agents"]),
                )
                item = tablet_chain_stage_item(record["event_id"], record["tick"], stage)
                if item["event_key"] in seen_keys or (stage.headline, stage.summary) in seen_content:
                    continue
                items.append(item)
                seen_keys.add(item["event_key"])
                seen_content.add((stage.headline, stage.summary))
            return {
                "world_day": day,
                "items": items,
            }

    def _migrate_story_day(self, store: WorldStore, day: int) -> None:
        """Switch dialogue in place only for the two modes of the same ruleset."""
        version = self._story_graph_version()
        other = (
            DAILY_STORY_GRAPH_VERSION if self.experience_mode == "local"
            else f"{DAILY_STORY_GRAPH_VERSION}_local"
        )
        with store.transaction():
            progress = store.get_daily_story_progress(day, other)
            if progress is not None and progress["status"] == "active":
                old = self._ready_graph(store.get_daily_story_graph(day, other))
                if old is None:
                    raise ValueError("active story graph is missing")
                events = tuple(self._find_event(store, eid) for eid in old.source_event_ids)
                names = {a.agent_id: a.display_name for a in store.list_agents()}
                graph = self._build_daily_story_graph(store, day, old.source_tick, events, names)
                if any(
                    (a.node_id, a.kind, a.customer_id, a.next_node_id, a.branch_targets)
                    != (b.node_id, b.kind, b.customer_id, b.next_node_id, b.branch_targets)
                    for a, b in zip(old.nodes, graph.nodes, strict=True)
                ):
                    raise ValueError("mode switch changed the daily story structure")
                store.switch_daily_story_mode(day, other, version, graph.to_dict())
            migration = store.migrate_incompatible_daily_story(day, version)
        if migration is not None:
            emit_timing("story_graph_migrated", **migration)

    def prepare_story_day(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Prepare only deterministic day metadata; dialogue is on-demand."""

        with self._lock, WorldStore(self.db_path) as store:
            with store.transaction():
                self._release_legacy_save_gate(store)
                self._recover_unacknowledged_settlement(store)
                day_index = int(store.get_meta("current_story_day", "1") or 1)
            self._migrate_story_day(store, day_index)
            self._ensure_city_event_chain(store, day_index)
            # Entering the bar must never wait for a remote provider when
            # prefetch is enabled.  Keep the legacy synchronous path when
            # prefetch is disabled so existing installations retain their
            # stage-27 behaviour (including DAY13+ provider events).
            event_provider = None
            if (
                not self.prefetch_days and self.experience_mode == "agent"
                and store.get_daily_story_progress(day_index, self._story_graph_version()) is None
            ):
                try:
                    event_provider = self.provider_factory()
                except Exception as exc:
                    emit_timing(
                        "world_event_generation_fallback",
                        day=day_index,
                        error_type=type(exc).__name__,
                    )
                    self._report_error("world event provider unavailable", exc)
            self._ensure_scheduled_public_event(store, event_provider, day=day_index)
            shift_phase = store.get_meta("shift_phase", _SHIFT_PHASE_PLAYING)
            last_completed_story_day = int(
                store.get_meta("last_completed_story_day", "0") or 0
            )
            opening_seen = (
                store.get_meta(f"bridge_ack:opening_day_{day_index}") is not None
            )
        # The old implementation called the provider for every customer and
        # every possible drink branch here.  That made entering the room wait
        # for an entire day's dialogue.  A local skeleton is sufficient for
        # the cursor/order rules; the selected scene is materialized later by
        # the scene job worker.
        self.prepare_daily_story_skeleton(day_index)
        if self.prefetch_days:
            self._start_daily_story_generation(day_index + 1)
        return {
            "world_day": day_index,
            "status": "ready",
            "opening_seen": opening_seen,
            "shift_phase": shift_phase,
            "last_completed_story_day": last_completed_story_day,
        }

    def _build_daily_story_graph(
        self,
        store: WorldStore,
        day_index: int,
        source_tick: int,
        events: tuple[dict[str, Any], ...],
        display_names: Mapping[str, str],
        engine: SimulationEngine | None = None,
    ) -> DailyStoryGraph:
        """Build the same cursor and orders with or without generated dialogue."""
        nodes: list[StoryGraphNode] = []
        used_flavors: set[str] = set()
        public_event = self._public_world_event_for_day(store, day_index)
        for index, event in enumerate(events, start=1):
            event = self._augment_event_with_public_context(event, public_event)
            # The vanilla day-10+ rhythm places the break before the third
            # customer. Keep that boundary in provider context as well, so
            # second-half lines do not accidentally reopen the day or talk as
            # if the jukebox had just been selected. The native jukebox is
            # reopened separately by the GameMaker break hand-off.
            shift_phase = "first_half" if index < 3 else "second_half"
            prefix = f"day_{day_index}_customer_{index}"
            arrival_id = f"{prefix}_arrival"
            merge_id = f"{prefix}_merge"
            next_arrival_id = (
                f"day_{day_index}_customer_{index + 1}_arrival"
                if index < len(events)
                else None
            )
            perspective = narrative.perspective_for_event(event, display_names, source_tick)
            topic = perspective.event_topic
            customer = narrative.customer(narrative.participants(event))
            order = daily_order_for_customer(customer, int(event["event_id"]), day_index, used_flavors)
            used_flavors.add(order.preference_tags[0])
            arrival_scene = self._dialogue.arrival(
                event,
                display_names,
                source_tick,
                engine,
                scene_id=f"{prefix}_order",
                order=order,
                shift_phase=shift_phase,
            )
            order = arrival_scene.order
            if order is None:
                raise ValueError("generated daily arrival did not contain an order")
            order_id = f"order_day_{day_index}_{index}"
            if self.experience_mode == "local":
                order_id += "_local"
            order = replace(order, order_id=order_id)
            arrival_scene = replace(arrival_scene, order=order)
            branch_targets = tuple(
                (category.value, f"{prefix}_{category.value}")
                for category in ServiceCategory
            )
            nodes.append(
                StoryGraphNode(
                    arrival_id,
                    StoryNodeKind.ARRIVAL_ORDER,
                    order.customer_id,
                    topic,
                    scene=arrival_scene,
                    branch_targets=branch_targets,
                )
            )
            for category in ServiceCategory:
                result = self._candidate_result(order, category)
                result_topic = scene_dialogue.result_premise(
                    order,
                    result,
                    topic,
                    perspective.personal_stake,
                    perspective.unresolved_question,
                )
                reaction = self._dialogue.reaction(
                    order,
                    result,
                    int(event["event_id"]),
                    source_tick,
                    engine,
                    scene_id=f"{prefix}_{category.value}",
                    shift_phase=shift_phase,
                    event_topic=topic,
                    personal_stake=perspective.personal_stake,
                    unresolved_question=perspective.unresolved_question,
                )
                nodes.append(
                    StoryGraphNode(
                        f"{prefix}_{category.value}",
                        StoryNodeKind.RESULT_DIALOGUE,
                        order.customer_id,
                        result_topic,
                        scene=reaction,
                        service_category=category,
                        next_node_id=merge_id,
                    )
                )
            nodes.append(
                StoryGraphNode(
                    merge_id,
                    StoryNodeKind.MERGE,
                    None,
                    "",
                    next_node_id=next_arrival_id,
                )
            )
        return DailyStoryGraph(
            f"daily_story_day_{day_index}",
            day_index,
            self._story_graph_version(),
            source_tick,
            tuple(int(event["event_id"]) for event in events),
            f"day_{day_index}_customer_1_arrival",
            f"day_{day_index}_customer_{len(events)}_merge",
            tuple(nodes),
        )

    @staticmethod
    def _daily_interlude_scene(day_index: int, kind: str) -> ScenePackage:
        scenes: dict[str, tuple[SceneLine, ...]] = {
            # Runtime pre-opening scenes are event-driven via
            # _generated_pre_opening_scene.  This tiny neutral fixture keeps
            # the helper useful for callers that only need scene metadata.
            "pre_opening": (
                SceneLine("preopen_1", "dana", SPEAKER_PORTRAITS["dana"], "neutral", "今天的消息传得挺快。"),
                SceneLine("preopen_2", "jill", None, "neutral", "嗯，先听听客人怎么说。"),
            ),
            "music_selection": (
                SceneLine("music_1", "jill", None, "neutral", "好了……"),
            ),
            "break": (
                SceneLine("break_1", "jill", None, "neutral", "Boss，我要去休息一下了。"),
                SceneLine("break_2", "dana", SPEAKER_PORTRAITS["dana"], "neutral", "去吧。"),
            ),
        }
        return ScenePackage(f"{kind}_day_{day_index}", scenes[kind])

    @staticmethod
    def _ready_graph(record: Mapping[str, Any] | None) -> DailyStoryGraph | None:
        if record is None or record["status"] != "ready":
            return None
        raw_graph = record["graph"]
        if not isinstance(raw_graph, Mapping):
            raise ValueError("ready daily story graph payload was invalid")
        graph = DailyStoryGraph.from_dict(raw_graph)
        if (
            graph.day_index != record["day_index"]
            or graph.generation_version != record["generation_version"]
            or graph.source_tick != record["source_tick"]
            or graph.source_event_ids != record["source_event_ids"]
        ):
            raise ValueError("ready daily story graph metadata was inconsistent")
        return graph

    def _publish_daily_story_graph(
        self, store: WorldStore, graph: DailyStoryGraph
    ) -> DailyStoryGraph:
        """Keep the first playable graph and its cursor, even on a late reply."""
        with store.transaction():
            cached = self._ready_graph(
                store.get_daily_story_graph(graph.day_index, graph.generation_version)
            )
            if cached is not None:
                return cached
            store.complete_daily_story_graph(
                graph.day_index, graph.generation_version, graph.to_dict()
            )
            return graph

    def prepare_daily_story_skeleton(self, day_index: int) -> DailyStoryGraph:
        """Persist a provider-free day skeleton without making API calls."""

        if isinstance(day_index, bool) or not isinstance(day_index, int) or day_index < 1:
            raise ValueError("day_index must be a positive integer")
        with self._lock, WorldStore(self.db_path) as store:
            self._ensure_city_event_chain(store, day_index)
            self._migrate_story_day(store, day_index)
            record = store.get_daily_story_graph(day_index, self._story_graph_version())
            cached = self._ready_graph(record)
            if cached is not None:
                return cached
            self._engine(store, MockProvider())
            self._ensure_day_one_public_events(store, day_index)
            self._ensure_character_story_events(store, day_index)
            self._ensure_scheduled_public_event(store, day=day_index)
            if record is None:
                source_events = self._daily_source_events(store.list_events(), day_index)
                if not source_events:
                    raise ValueError("world did not contain a story source event")
                source_tick = store.current_tick
                source_event_ids = tuple(int(event["event_id"]) for event in source_events)
            else:
                source_tick = int(record["source_tick"])
                source_event_ids = tuple(record["source_event_ids"])
                source_events = tuple(
                    self._find_event(store, event_id) for event_id in source_event_ids
                )
            names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
            graph = self._build_daily_story_graph(
                store, day_index, source_tick, source_events, names
            )
            # A worker can finish or fail while this local graph is being
            # built. Claim and publish together, without a visible draft.
            with store.transaction():
                record = store.begin_daily_story_graph(
                    day_index, self._story_graph_version(), source_tick, source_event_ids
                )
                cached = self._ready_graph(record)
                if cached is not None:
                    return cached
                store.complete_daily_story_graph(
                    day_index, graph.generation_version, graph.to_dict()
                )
            emit_timing(
                "story_skeleton_ready",
                day=day_index,
                customer_count=len(source_events),
            )
            return graph

    def _recover_unacknowledged_settlement(self, store: WorldStore) -> None:
        """Commit a settlement whose final client acknowledgement was lost.

        The legacy room can transition home as soon as the final result text is
        dismissed, destroying the temporary bridge controller before the
        settlement request or its HTTP callback runs. A completed daily-story
        cursor is already authoritative, so a subsequent apartment
        preparation request is a safe recovery point.
        """

        day_index = int(store.get_meta("current_story_day", "1") or 1)
        if store.has_completed_daily_story(day_index):
            self._commit_settlement(store, day_index, recovered=True)

    @staticmethod
    def _commit_settlement(
        store: WorldStore, day_index: int, *, recovered: bool = False
    ) -> None:
        """Commit the current shift inside the caller's ACK or recovery transaction."""
        income = int(store.get_meta("player_shift_income", "0") or 0)
        store.set_meta(f"player_shift_income_day_{day_index}", income)
        store.set_meta("player_shift_income", 0)
        store.set_meta("last_completed_story_day", day_index)
        store.set_meta("current_story_day", day_index + 1)
        store.set_meta("shift_phase", _SHIFT_PHASE_PLAYING)
        store.set_current_tick(store.current_tick + DAY_MINUTES)
        store.append_event(
            store.current_tick,
            "player_shift_completed",
            None,
            payload={
                "story_day": day_index,
                "income": income,
                "next_story_day": day_index + 1,
                **({"recovered": True} if recovered else {}),
            },
        )

    @staticmethod
    def _release_legacy_save_gate(store: WorldStore) -> None:
        """Make Stage 10 worlds playable without requiring a new paired save."""

        if (
            store.get_meta("shift_phase", _SHIFT_PHASE_PLAYING)
            == _SHIFT_PHASE_SAVE_REQUIRED
        ):
            store.set_meta("shift_phase", _SHIFT_PHASE_PLAYING)

    @staticmethod
    def _candidate_result(
        order: DrinkOrder, category: ServiceCategory
    ) -> ServiceResult:
        alcoholic = order.alcohol_requirement is not AlcoholRequirement.FORBIDDEN
        if category in {ServiceCategory.EXACT, ServiceCategory.SPECIAL}:
            beverage_id = order.requested_drink_id
            beverage_name = order.requested_name
        elif category is ServiceCategory.ACCEPTABLE:
            beverage_id = "acceptable_alternative"
            beverage_name = "另一杯符合偏好的饮品"
        else:
            beverage_id = "incorrect_drink"
            beverage_name = "不符合点单的饮品"
        return ServiceResult(
            order.order_id,
            order.customer_id,
            category,
            beverage_id,
            beverage_name,
            alcoholic,
        )

    @staticmethod
    def _daily_source_events(
        events: list[dict[str, Any]],
        story_day: int | None = None,
    ) -> tuple[dict[str, Any], ...]:
        selected: list[dict[str, Any]] = []
        customers: set[str] = set()
        # Character arcs are the concrete canon for bar conversations. Public
        # headlines remain useful background and only fill an empty seat.
        character_events = [
            event
            for event in events
            if event["event_type"] == "character_story_stage"
            and (
                story_day is None
                or not isinstance(event.get("payload"), Mapping)
                or int(event["payload"].get("stage_day", -1)) == story_day
            )
        ]
        has_character_canon = bool(character_events)
        if story_day is not None and (has_character_canon or story_day > 1):
            # Prefer today's arcs. Once they end, rotate the available
            # customers and use their latest narrative event.
            by_customer: dict[str, dict[str, Any]] = {}
            for event in reversed(events):
                if event["event_type"] not in _NARRATIVE_EVENT_TYPES:
                    continue
                payload = event.get("payload")
                if isinstance(payload, Mapping) and int(payload.get("stage_day", 0)) > story_day:
                    continue
                customer = narrative.customer(narrative.participants(event))
                by_customer.setdefault(customer, event)
            today = {}
            for event in character_events:
                customer = narrative.customer(narrative.participants(event))
                today.setdefault(customer, event)
            rotation = ("alma", "sei", "dorothy", "stella")
            start = (story_day - 1) % len(rotation)
            seats = rotation[start:] + rotation[:start]
            selected = [today[c] for c in seats if c in today]
            selected.extend(by_customer[c] for c in seats if c not in today and c in by_customer)
            return tuple(selected[:MAX_DAILY_CUSTOMERS])
        ordered = [
            *character_events,
            *reversed(events),
        ] if has_character_canon else [
            *[event for event in events if event["event_type"] == "public_world_event"],
            *reversed(events),
        ]
        for event in ordered:
            if event["event_type"] not in _NARRATIVE_EVENT_TYPES:
                continue
            customer = narrative.customer(
                narrative.participants(event)
            )
            if customer in customers:
                continue
            selected.append(event)
            customers.add(customer)
            if len(selected) == MAX_DAILY_CUSTOMERS:
                break
        if not has_character_canon:
            selected.reverse()
        return tuple(selected)

    def prepare_daily_story_graph(self, day_index: int) -> DailyStoryGraph:
        """Generate or replay one bounded day without committing draft effects."""

        if isinstance(day_index, bool) or not isinstance(day_index, int) or day_index < 1:
            raise ValueError("day_index must be a positive integer")
        if self.experience_mode == "local":
            # The local experience is fully deterministic and has no reason to
            # enter the provider generation path used by Agent mode.
            return self.prepare_daily_story_skeleton(day_index)
        started = monotonic_seconds()
        emit_timing("story_graph_start", day=day_index)
        with self._provider_generation_lock, WorldStore(self.db_path) as store:
            self._ensure_city_event_chain(store, day_index)
            self._migrate_story_day(store, day_index)
            provider: Any | None = None
            provider_error: Exception | None = None
            record = store.get_daily_story_graph(
                day_index, self._story_graph_version()
            )
            graph = self._ready_graph(record)
            if graph is not None:
                emit_timing(
                    "story_graph_ready_cached",
                    day=day_index,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                return graph

            if record is None:
                self._engine(store, MockProvider())
                self._ensure_day_one_public_events(store, day_index)
                self._ensure_character_story_events(store, day_index)
                # Materialize the day's provider event before taking the
                # source-event snapshot.  Otherwise a freshly generated LLM
                # event would be persisted too late to appear in the graph.
                try:
                    provider = self.provider_factory()
                except Exception as exc:
                    provider_error = exc
                    emit_timing(
                        "world_event_generation_fallback",
                        day=day_index,
                        error_type=type(exc).__name__,
                    )
                    self._report_error("world event provider unavailable", exc)
                    if self.prefetch_days == 1 and self.allow_provider_fallback:
                        provider = MockProvider()
                self._ensure_scheduled_public_event(store, provider, day=day_index)
                source_events = self._daily_source_events(store.list_events(), day_index)
                if not source_events:
                    raise ValueError("world did not contain a story source event")
                source_tick = store.current_tick
                source_event_ids = tuple(
                    int(event["event_id"]) for event in source_events
                )
            else:
                source_tick = int(record["source_tick"])
                source_event_ids = tuple(record["source_event_ids"])

            started_record = store.begin_daily_story_graph(
                day_index, self._story_graph_version(), source_tick, source_event_ids
            )
            cached = self._ready_graph(started_record)
            if cached is not None:
                return cached
            try:
                if provider_error is not None and not (
                    self.prefetch_days == 1 and self.allow_provider_fallback
                ):
                    raise provider_error
                if provider is None:
                    provider = self.provider_factory()
                # A prefetched graph owns its future day's public event.  Do
                # this only after obtaining the provider so an LLM candidate
                # request is confined to the daemon worker, never today's
                # prepare request.
                self._ensure_scheduled_public_event(
                    store, provider, day=day_index
                )
                engine = self._engine(store, provider)
                source_events = tuple(
                    self._find_event(store, event_id)
                    for event_id in source_event_ids
                )
                display_names = {
                    agent.agent_id: agent.display_name for agent in store.list_agents()
                }
                try:
                    graph = self._build_daily_story_graph(
                        store,
                        day_index,
                        source_tick,
                        source_events,
                        display_names,
                        engine,
                    )
                except BYOKError as exc:
                    if not self.allow_provider_fallback:
                        raise
                    # A remote provider is useful for richer drafts, but a
                    # transient transport/response/budget error must not make
                    # the player's first O.S. day unplayable. Regenerate the
                    # bounded graph with deterministic local dialogue; no
                    # provider text or failed draft is committed.
                    self._report_error("daily story provider fallback", exc)
                    emit_timing(
                        "story_graph_provider_fallback",
                        day=day_index,
                        error_type=type(exc).__name__,
                    )
                    graph = self._build_daily_story_graph(
                        store, day_index, source_tick, source_events, display_names
                    )
                graph = self._publish_daily_story_graph(store, graph)
                emit_timing(
                    "story_graph_ready",
                    day=day_index,
                    customer_count=len(source_events),
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                return graph
            except Exception as exc:
                with store.transaction():
                    cached = self._ready_graph(
                        store.get_daily_story_graph(day_index, self._story_graph_version())
                    )
                    if cached is not None:
                        return cached
                    store.fail_daily_story_graph(
                        day_index, self._story_graph_version(), type(exc).__name__
                    )
                emit_timing(
                    "story_graph_error",
                    day=day_index,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                    error_type=type(exc).__name__,
                )
                self._report_error("daily story graph generation", exc)
                raise

    @staticmethod
    def _find_event(store: WorldStore, event_id: int) -> dict[str, Any]:
        event = store.get_event(event_id)
        if event is None:
            raise ValueError("persisted bridge event was missing")
        return event

    @classmethod
    def _public_world_event_for_day(
        cls, store: WorldStore, day_index: int
    ) -> dict[str, Any] | None:
        """Return the durable public headline selected for ``day_index``.

        Public events do not carry authority over the story graph.  This
        lookup only joins the selected event into dialogue observations.  The
        selection receipts are checked first so events from earlier days can
        never leak into a later day's prompt; the latest-event fallback keeps
        manually published Day 1 events useful on legacy databases.
        """

        records = [
            event
            for event in store.list_events()
            if event.get("event_type") in {"public_world_event", "city_event_chain_stage"}
            and isinstance(event.get("payload"), Mapping)
        ]
        if not records:
            return None
        by_id = {int(event["event_id"]): event for event in records}

        def event_from_meta(key: str) -> dict[str, Any] | None:
            raw = store.get_meta(key)
            if raw is None:
                return None
            try:
                value = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            if not isinstance(value, Mapping):
                return None
            try:
                event_id = int(value.get("event_id", 0))
            except (TypeError, ValueError):
                event_id = 0
            if event_id in by_id:
                return by_id[event_id]
            event_key = value.get("event_key")
            if isinstance(event_key, str):
                return next(
                    (
                        event
                        for event in records
                        if event.get("payload", {}).get("event_key") == event_key
                    ),
                    None,
                )
            return None

        # LLM selection metadata contains an event id and is authoritative for
        # the current day.  Stage 26 selection uses a key plus a receipt.
        selected = event_from_meta(f"llm_public_event_selection:{day_index}")
        if selected is not None:
            return selected
        scheduled = event_from_meta(f"scheduled_public_event_selection:{day_index}")
        if scheduled is not None:
            return scheduled
        chain_stages = [
            event for event in records
            if event.get("event_type") == "city_event_chain_stage"
            and isinstance(event.get("payload"), Mapping)
            and int(event["payload"].get("stage_day", 0)) <= day_index
        ]
        if chain_stages:
            return max(
                chain_stages,
                key=lambda event: int(event["payload"].get("stage_day", 0)),
            )
        if day_index == 1:
            for event in reversed(records):
                event_key = event.get("payload", {}).get("event_key")
                if isinstance(event_key, str) and event_key.startswith("city_news_day_1_"):
                    continue
                return event
            return records[-1]
        return None

    @staticmethod
    def _augment_event_with_public_context(
        event: Mapping[str, Any], public_event: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """Copy an event with a bounded public-world observation for dialogue."""

        if public_event is None or event.get("event_type") == "public_world_event":
            return dict(event)
        public_payload = public_event.get("payload")
        if not isinstance(public_payload, Mapping):
            return dict(event)
        context = {
            key: public_payload[key]
            for key in ("category", "status", "headline", "summary", "affected_agents")
            if key in public_payload
        }
        if not context:
            return dict(event)
        copy = dict(event)
        payload = event.get("payload")
        merged_payload = dict(payload) if isinstance(payload, Mapping) else {}
        merged_payload["public_world_event_context"] = context
        copy["payload"] = merged_payload
        return copy

    @staticmethod
    def _dialogue_memory_summary(
        scene: ScenePackage, display_names: Mapping[str, str], observer_id: str,
        *, heard_only: bool = False,
    ) -> str:
        """Create an observer-specific recollection instead of a shared transcript."""
        own_lines = [
            f"{display_names.get(line.speaker_id, line.speaker_id)}：{line.text}"
            for line in scene.lines
            if line.speaker_id == observer_id
        ]
        heard_lines = [
            f"{display_names.get(line.speaker_id, line.speaker_id)}：{line.text}"
            for line in scene.lines
            if line.speaker_id is not None
            and line.speaker_id != observer_id
            and line.speaker_id in narrative.AGENT_IDS
        ]
        if heard_only:
            heard_text = " / ".join(heard_lines) or "（没有听到其他角色发言）"
            return f"以{display_names.get(observer_id, observer_id)}的视角，记录这次公开对话中听到的其他角色谈话：{heard_text}"[:480]
        own_text = " / ".join(own_lines) or "（没有发言）"
        return f"以{display_names.get(observer_id, observer_id)}的视角，记录这次公开对话中亲自参与的交谈。自己的言行：{own_text}"[:480]

    @staticmethod
    def _remember_generated_dialogue(
        store: WorldStore,
        scene: ScenePackage,
        source_event_id: int,
    ) -> None:
        if not scene.lines:
            return
        # Arrival and result scenes may use local fallback line ids.  They
        # are still real customer conversations and should feed later
        # continuity; ambient/interlude scenes must remain out of memory.
        is_customer_scene = scene.order is not None or "_customer_" in scene.scene_id
        if not is_customer_scene and not all(
            line.line_id.startswith("dialogue_") for line in scene.lines
        ):
            return
        speakers = tuple(dict.fromkeys(line.speaker_id for line in scene.lines))
        source_event = next(
            (item for item in store.list_events() if item["event_id"] == source_event_id),
            None,
        )
        event_payload = source_event.get("payload", {}) if source_event else {}
        event_participants = event_payload.get("participants", [])
        if not isinstance(event_participants, (list, tuple)):
            event_participants = []
        known_participants = tuple(
            dict.fromkeys(
                item
                for item in (
                    *speakers,
                    *event_participants,
                )
                if item in narrative.AGENT_IDS
            )
        )
        participants = known_participants
        if not participants:
            return
        display_names = {
            agent.agent_id: agent.display_name for agent in store.list_agents()
        }
        memory_event_id = store.append_event(
            store.current_tick,
            "agent_dialogue_completed",
            participants[0],
            participants[1] if len(participants) > 1 else None,
            {
                "scene_id": scene.scene_id,
                "source_event_id": source_event_id,
                "participants": list(speakers),
                "summary": f"参与者：{', '.join(speakers)}；已为每位在场角色保存独立视角摘要。",
            },
        )
        tags = {"dialogue", "va11_hall_a", *speakers}
        for participant_id in participants:
            own_lines = sum(1 for line in scene.lines if line.speaker_id == participant_id)
            heard_lines = sum(
                1 for line in scene.lines
                if line.speaker_id in narrative.AGENT_IDS and line.speaker_id != participant_id
            )
            if own_lines:
                store.append_memory(
                    participant_id,
                    memory_event_id,
                    0.75,
                    WorldSceneService._dialogue_memory_summary(scene, display_names, participant_id),
                    tags,
                    source_type="direct",
                    confidence=0.95,
                    visibility="participants",
                    canonical_key=f"dialogue:{scene.scene_id}:{participant_id}:direct",
                )
            if heard_lines:
                store.append_memory(
                    participant_id,
                    memory_event_id,
                    0.65,
                    WorldSceneService._dialogue_memory_summary(
                        scene, display_names, participant_id, heard_only=True
                    ),
                    tags,
                    source_type="heard",
                    confidence=0.82,
                    visibility="participants",
                    canonical_key=f"dialogue:{scene.scene_id}:{participant_id}:heard",
                )

    @staticmethod
    def _persist_dialogue_transcript(
        store: WorldStore,
        *,
        story_day: int,
        scene_id: str,
        lines: list[dict[str, str]],
    ) -> None:
        """Write one displayed scene transcript to the event ledger.

        ACKs are normally idempotent already, but keeping an explicit receipt
        also makes this safe when an older client retries after a partial
        bridge hand-off.  The transcript contains only rendered line data;
        prompts, provider responses, and credentials never enter the ledger.
        The caller holds the store transaction.
        """

        payload = {
            "story_day": story_day,
            "scene_id": scene_id,
            "lines": lines,
        }
        payload_json = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        receipt_key = f"dialogue_transcript:{scene_id}"
        prior = store.get_meta(receipt_key)
        if prior is not None:
            # A matching receipt is the common retry path.  Do not append a
            # second event even if the scene ACK receipt was lost.
            return
        # Migrate/repair an event written by the pre-receipt implementation
        # without creating a duplicate transcript.
        for event in store.list_events():
            if event.get("event_type") != "dialogue_transcript":
                continue
            existing = event.get("payload")
            if (
                isinstance(existing, Mapping)
                and existing.get("scene_id") == scene_id
                and existing.get("story_day") == story_day
                and existing.get("lines") == lines
            ):
                store.set_meta(receipt_key, payload_json)
                return
        store.append_event(store.current_tick, "dialogue_transcript", None, payload=payload)
        store.set_meta(receipt_key, payload_json)

    @staticmethod
    def _story_node(graph: DailyStoryGraph, node_id: str) -> StoryGraphNode:
        node = next((item for item in graph.nodes if item.node_id == node_id), None)
        if node is None:
            raise ValueError("daily story cursor referenced a missing node")
        return node

    @staticmethod
    def _story_source_event_id(
        graph: DailyStoryGraph, node: StoryGraphNode
    ) -> int:
        arrivals = [
            item for item in graph.nodes if item.kind is StoryNodeKind.ARRIVAL_ORDER
        ]
        for index, arrival in enumerate(arrivals):
            if arrival.node_id == node.node_id:
                return graph.source_event_ids[index]
        raise ValueError("daily story arrival did not have a source event")

    @staticmethod
    def _ambient_scene(day_index: int, kind: str) -> ScenePackage:
        if kind == "opening":
            texts = (
                "Jill 到了酒吧。",
            )
        elif kind == "doorbell":
            texts = ("门铃响了。",)
        elif kind == "closing":
            texts = ("最后一位客人离开后，门铃安静了下来。",)
        else:
            texts = ("酒馆暂时安静了下来。",)
        return ScenePackage(
            f"{kind}_day_{day_index}",
            tuple(
                SceneLine(f"ambient_{index}", None, None, "neutral", text)
                for index, text in enumerate(texts, start=1)
            ),
        )

    @staticmethod
    def _settlement_scene(day_index: int, income: int) -> ScenePackage:
        return ScenePackage(
            f"settlement_day_{day_index}",
            (
                SceneLine(
                    "settlement_close",
                    None,
                    None,
                    "neutral",
                    f"Jill 收好最后一只杯子。今晚的营业收入是 ¥{income}。",
                ),
                SceneLine(
                    "settlement_home",
                    None,
                    None,
                    "neutral",
                    "回到家后，Jill 还可以看看当天的新闻，再整理一下房间。",
                ),
                SceneLine(
                    "settlement_save",
                    None,
                    None,
                    "neutral",
                    "需要时可以在平板中存档；准备好后就能开始新的营业日。",
                ),
            ),
        )

    def _start_daily_story_generation(self, day_index: int) -> None:
        if self.prefetch_days != 1:
            return

        def persist_status(status: str, **fields: Any) -> None:
            """Persist a bounded background-generation receipt for diagnostics."""
            try:
                with WorldStore(self.db_path) as store:
                    prior = store.get_meta(f"background_generation:{day_index}")
                    try:
                        previous = json.loads(prior or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        previous = {}
                    if not isinstance(previous, dict):
                        previous = {}
                    payload: dict[str, Any] = {
                        "day": day_index,
                        "status": status,
                        "generation_version": self._story_graph_version(),
                        **fields,
                    }
                    if previous.get("status") == "timeout" or previous.get("timeout_observed"):
                        payload["timeout_observed"] = True
                    with store.transaction():
                        store.set_meta(
                            f"background_generation:{day_index}",
                            json.dumps(payload, separators=(",", ":"), sort_keys=True),
                        )
            except Exception as exc:
                # Diagnostics must never make the player flow fail.
                self._report_error("background generation receipt", exc)

        def generate() -> None:
            started = monotonic_seconds()
            persist_status("running")
            try:
                graph = self.prepare_daily_story_graph(day_index)
                with WorldStore(self.db_path) as store:
                    attempt = store.get_meta(f"llm_public_event_attempt:{day_index}")
                    used_fallback = False
                    if attempt is not None:
                        try:
                            used_fallback = (
                                json.loads(attempt).get("status") == "fallback"
                            )
                        except (TypeError, ValueError, json.JSONDecodeError):
                            pass
                    status = "fallback" if used_fallback else "ready"
                    persist_status(
                        status,
                        node_count=len(graph.nodes),
                        elapsed_ms=round((monotonic_seconds() - started) * 1000),
                    )
                emit_timing(
                    "background_generation_fallback" if used_fallback else "background_generation_ready",
                    day=day_index,
                    node_count=len(graph.nodes),
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
            except Exception as exc:
                # The worker is intentionally daemonized.  A provider request
                # cannot be force-cancelled safely; if it outlives process
                # shutdown its result is simply not observed by the client.
                emit_timing(
                    "background_generation_error",
                    day=day_index,
                    error_type=type(exc).__name__,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                persist_status(
                    "error",
                    error_type=type(exc).__name__,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                self._report_error("background daily story generation", exc)
            finally:
                with self._worker_lock:
                    current = self._generation_threads.get(day_index)
                    if current is threading.current_thread():
                        self._generation_threads.pop(day_index, None)
                    self._generation_cancel_reports.discard(day_index)

        worker = threading.Thread(
            target=generate,
            name=f"open-shift-story-day-{day_index}",
            daemon=True,
        )
        with self._worker_lock:
            existing = self._generation_threads.get(day_index)
            if existing is not None and existing.is_alive():
                return
            emit_timing("background_generation_start", day=day_index)
            self._generation_threads[day_index] = worker
            worker.start()

    def wait_for_background_generation(self, timeout_seconds: float = 5.0) -> None:
        """Wait for currently scheduled graph workers, primarily for clean shutdown."""

        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be non-negative")
        deadline = time.monotonic() + timeout_seconds
        with self._worker_lock:
            workers = tuple(self._generation_threads.items())
        for day_index, worker in workers:
            remaining = max(0.0, deadline - time.monotonic())
            worker.join(remaining)
            if worker.is_alive() and day_index not in self._generation_cancel_reports:
                # Python cannot safely interrupt an urllib request in a
                # worker.  Report the timeout as a cancellation request only;
                # the daemon worker may finish later and its durable result is
                # still protected by the normal idempotent receipts.
                emit_timing(
                    "background_generation_cancel",
                    day=day_index,
                    reason="wait_timeout",
                    force_cancelled=False,
                )
                with WorldStore(self.db_path) as store:
                    prior = store.get_meta(f"background_generation:{day_index}")
                try:
                    payload = json.loads(prior or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                payload.update(
                    {
                        "day": day_index,
                        "status": "timeout",
                        "generation_version": self._story_graph_version(),
                        "timeout_seconds": timeout_seconds,
                        "timeout_observed": True,
                    }
                )
                with WorldStore(self.db_path) as store, store.transaction():
                    store.set_meta(
                        f"background_generation:{day_index}",
                        json.dumps(payload, separators=(",", ":"), sort_keys=True),
                    )
                self._generation_cancel_reports.add(day_index)

    @staticmethod
    def _persist_ambient_request(
        store: WorldStore,
        request: Mapping[str, Any],
        scene: ScenePackage,
    ) -> ScenePackage:
        request_id = str(request["request_id"])
        request_json = json.dumps(
            dict(request), separators=(",", ":"), sort_keys=True
        )
        meta_key = f"bridge_open:{request_id}"
        prior = store.get_meta(meta_key)
        if prior is not None:
            record = json.loads(prior)
            if record.get("request") != request_json:
                raise BridgeError(
                    409,
                    "request_id_conflict",
                    "request_id was already used with different content",
                )
            persisted_scene = record.get("scene")
            if isinstance(persisted_scene, dict):
                return ScenePackage.from_dict(persisted_scene)
        with store.transaction():
            store.set_meta(
                meta_key,
                json.dumps(
                    {"dialogue_version": 3, "request": request_json, "scene": scene.to_dict()},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
            store.set_meta(f"bridge_scene:{scene.scene_id}", "ambient")
            store.set_meta(
                f"bridge_scene_payload:{scene.scene_id}",
                json.dumps(
                    scene.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        return scene

    def _pre_opening_scene(self, store: WorldStore, day_index: int) -> ScenePackage:
        pre_opening_key = self._materialized_scene_key(f"pre_opening_day_{day_index}")
        pre_opening_payload = store.get_meta(pre_opening_key)
        if isinstance(pre_opening_payload, str):
            try:
                pre_opening = ScenePackage.from_dict(json.loads(pre_opening_payload))
            except (TypeError, ValueError, json.JSONDecodeError):
                pre_opening = None
        else:
            pre_opening = None
        if pre_opening is None:
            source_events = self._daily_source_events(store.list_events(), day_index)
            if not source_events:
                raise ValueError("world did not contain a story source event")
            public_event = self._public_world_event_for_day(store, day_index)
            source_event = self._augment_event_with_public_context(
                source_events[0], public_event
            )
            names = {
                agent.agent_id: agent.display_name for agent in store.list_agents()
            }
            if self.experience_mode == "local":
                pre_opening = scene_dialogue.local_pre_opening_scene(day_index)
            else:
                try:
                    provider = self.provider_factory()
                    pre_opening = self._dialogue.pre_opening(
                        day_index,
                        source_event,
                        names,
                        store.current_tick,
                        self._engine(store, provider),
                        provider,
                    )
                except Exception as exc:
                    if not self.allow_provider_fallback:
                        raise
                    self._report_error("pre-opening dialogue provider fallback", exc)
                    pre_opening = self._dialogue.pre_opening(
                        day_index,
                        source_events[0],
                        names,
                        store.current_tick,
                        self._engine(store, MockProvider()),
                        MockProvider(),
                    )
            store.set_meta(
                pre_opening_key,
                json.dumps(pre_opening.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            )
        return pre_opening

    def _open_daily_story_scene(
        self, request: Mapping[str, Any]
    ) -> ScenePackage:
        with WorldStore(self.db_path) as day_store:
            day_index = int(day_store.get_meta("current_story_day", "1") or 1)
        self.prepare_daily_story_skeleton(day_index)
        request_id = str(request["request_id"])
        request_json = json.dumps(
            dict(request), separators=(",", ":"), sort_keys=True
        )
        with self._lock, WorldStore(self.db_path) as store:
            self._release_legacy_save_gate(store)
            self._ensure_scheduled_public_event(store)
            graph_record = store.get_daily_story_graph(
                day_index, self._story_graph_version()
            )
            if graph_record is None or graph_record["status"] != "ready":
                raise BridgeError(
                    503,
                    "story_skeleton_unavailable",
                    "the local story skeleton could not be prepared",
                )
            raw_graph = graph_record["graph"]
            if not isinstance(raw_graph, Mapping):
                raise ValueError("ready daily story graph payload was invalid")
            graph = DailyStoryGraph.from_dict(raw_graph)
            # Clear stale client hand-off markers before any opening gate can
            # return a scene. Older acceptance databases may retain this flag
            # even though the cursor is not at customer three anymore.
            break_pending_key = f"break_pending_day_{day_index}"
            break_pending = store.get_meta(break_pending_key) == "1"
            progress = store.get_daily_story_progress(
                day_index, self._story_graph_version()
            )
            expected_break_node = f"day_{day_index}_customer_3_arrival"
            if break_pending and (
                progress is None
                or progress["status"] != "active"
                or progress["current_node_id"] != expected_break_node
            ):
                store.set_meta(break_pending_key, "0")
                emit_timing(
                    "daily_flow_gate",
                    day=day_index,
                    gate="break_stale_cleared",
                    current_node_id=(
                        progress["current_node_id"] if progress is not None else None
                    ),
                )
                break_pending = False
            opening = self._ambient_scene(day_index, "opening")
            if store.get_meta(f"bridge_ack:{opening.scene_id}") is None:
                return self._persist_ambient_request(store, request, opening)
            doorbell = self._ambient_scene(day_index, "doorbell")
            if store.get_meta(f"bridge_ack:{doorbell.scene_id}") is None:
                return self._persist_ambient_request(store, request, doorbell)
            # Local and Agent openings have distinct scene IDs but share
            # the same one-time gate, including after a mid-shift switch.
            if all(
                store.get_meta(f"bridge_ack:pre_opening_day_{day_index}{suffix}") is None
                for suffix in ("", "_local")
            ):
                pre_opening = self._pre_opening_scene(store, day_index)
                emit_timing("daily_flow_gate", day=day_index, gate="pre_opening")
                return self._persist_ambient_request(store, request, pre_opening)
            music_selection = self._daily_interlude_scene(day_index, "music_selection")
            if store.get_meta(f"bridge_ack:{music_selection.scene_id}") is None:
                emit_timing("daily_flow_gate", day=day_index, gate="music_selection")
                return self._persist_ambient_request(store, request, music_selection)
            break_scene = self._daily_interlude_scene(day_index, "break")
            if break_pending:
                if store.get_meta(f"bridge_ack:{break_scene.scene_id}") is None:
                    emit_timing("daily_flow_gate", day=day_index, gate="break")
                    return self._persist_ambient_request(store, request, break_scene)
            meta_key = f"bridge_open:{request_id}"
            prior = store.get_meta(meta_key)
            if prior is not None:
                record = json.loads(prior)
                if record.get("request") != request_json:
                    raise BridgeError(
                        409,
                        "request_id_conflict",
                        "request_id was already used with different content",
                    )
                persisted_scene = record.get("scene")
                if isinstance(persisted_scene, dict):
                    return ScenePackage.from_dict(persisted_scene)

            progress = store.get_daily_story_progress(
                day_index, self._story_graph_version()
            )
            if progress is None:
                raise ValueError("daily story progress was missing")
            if progress["status"] == "completed":
                closing = self._ambient_scene(day_index, "closing")
                if store.get_meta(f"bridge_ack:{closing.scene_id}") is None:
                    return self._persist_ambient_request(store, request, closing)
                income = int(store.get_meta("player_shift_income", "0") or 0)
                return self._persist_ambient_request(
                    store, request, self._settlement_scene(day_index, income)
                )
            node = self._story_node(graph, str(progress["current_node_id"]))
            if node.kind not in {
                StoryNodeKind.INTERLUDE,
                StoryNodeKind.ARRIVAL_ORDER,
                StoryNodeKind.RESULT_DIALOGUE,
            } or node.scene is None:
                raise ValueError("daily story cursor did not reference a playable scene")
            if node.kind in {StoryNodeKind.ARRIVAL_ORDER, StoryNodeKind.RESULT_DIALOGUE}:
                if node.kind is StoryNodeKind.ARRIVAL_ORDER:
                    source_event_id = self._story_source_event_id(graph, node)
                else:
                    commit = next(
                        (
                            item
                            for item in store.list_story_branch_commits()
                            if item["result_node_id"] == node.node_id
                        ),
                        None,
                    )
                    if commit is None:
                        raise ValueError("daily result node had no committed branch")
                    source_event_id = int(commit["service_event_id"])
            else:
                source_event_id = 0
            scene = node.scene
            materialized_key = self._materialized_scene_key(scene.scene_id)
            materialized_payload = store.get_meta(materialized_key)
            if materialized_payload is not None:
                persisted_materialized = json.loads(materialized_payload)
                if isinstance(persisted_materialized, dict):
                    scene = ScenePackage.from_dict(persisted_materialized)
            elif node.kind is StoryNodeKind.RESULT_DIALOGUE:
                # A draft contains a hypothetical drink. On resume, replay the
                # served drink or rephrase its outcome in the selected mode.
                receipt = json.loads(store.get_meta(f"bridge_order:{commit['order_id']}") or "{}")
                if receipt.get("scene") and commit["order_id"].endswith("_local") == (self.experience_mode == "local"):
                    scene = ScenePackage.from_dict(receipt["scene"])
                else:
                    served = self._find_event(store, source_event_id)["payload"]
                    order = DrinkOrder.from_dict(served["order"])
                    result = ServiceResult.from_dict(served["result"])
                    scene = self._service_feedback(order, result, source_event_id, scene.scene_id, node.topic)
            elif node.kind is StoryNodeKind.ARRIVAL_ORDER:
                # The skeleton contains the authoritative order and node IDs;
                # only the selected arrival dialogue is sent to the provider.
                event = self._find_event(store, source_event_id)
                event = self._augment_event_with_public_context(
                    event, self._public_world_event_for_day(store, day_index)
                )
                names = {
                    agent.agent_id: agent.display_name
                    for agent in store.list_agents()
                }
                if self.experience_mode == "local":
                    generated = self._dialogue.arrival(
                        event,
                        names,
                        store.current_tick,
                        None,
                        scene_id=scene.scene_id, order=node.scene.order,
                    )
                else:
                    try:
                        provider = self.provider_factory()
                        generated = self._dialogue.arrival(
                            event,
                            names,
                            store.current_tick,
                            self._engine(store, provider),
                            scene_id=scene.scene_id, order=node.scene.order,
                            validation_fallback_reporter=lambda reason: self._record_scene_validation_fallback(
                                store,
                                scene_id=scene.scene_id,
                                source_event_id=source_event_id,
                                story_day=day_index,
                                reason=reason,
                            ),
                        )
                    except Exception as exc:
                        if not self.allow_provider_fallback:
                            raise
                        self._report_error("arrival dialogue provider fallback", exc)
                        store.append_event(
                            store.current_tick,
                            "dialogue_provider_fallback",
                            event.get("actor_id"),
                            event.get("target_id"),
                            {
                                "error_type": type(exc).__name__,
                                "source_event_id": source_event_id,
                                "story_day": day_index,
                                "scene_id": scene.scene_id,
                            },
                        )
                        generated = scene_dialogue.fallback_scene(
                            event,
                            names,
                            store.current_tick,
                            scene_id=scene.scene_id, order=node.scene.order,
                            perspective=narrative.perspective_for_event(event, names, store.current_tick),
                        )
                if generated.order is None or node.scene.order is None:
                    raise ValueError("generated arrival did not contain an order")
                scene = generated
                store.set_meta(
                    materialized_key,
                    json.dumps(scene.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                )
            record = {
                "dialogue_version": 3,
                "request": request_json,
                "scene": scene.to_dict(),
                "story_day": day_index,
                "story_node_id": node.node_id,
            }
            with store.transaction():
                store.set_meta(
                    meta_key,
                    json.dumps(
                        record,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
                store.set_meta(
                    f"bridge_scene:{scene.scene_id}",
                    "ambient" if node.kind is StoryNodeKind.INTERLUDE else source_event_id,
                )
                store.set_meta(
                    f"bridge_scene_payload:{scene.scene_id}",
                    json.dumps(
                        scene.to_dict(),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
                store.set_meta(
                    f"story_scene_node:{scene.scene_id}",
                    json.dumps(
                        {"day_index": day_index, "node_id": node.node_id},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            return scene

    def scene_speaker_hint(self, request: Mapping[str, Any]) -> str | None:
        """Return the next known portrait without constructing a provider."""

        if not self.daily_story_mode:
            return None
        with self._lock, WorldStore(self.db_path) as store:
            day_index = int(store.get_meta("current_story_day", "1") or 1)
            if store.get_meta(f"bridge_ack:opening_day_{day_index}") is None:
                return None
            graph_record = store.get_daily_story_graph(
                day_index, self._story_graph_version()
            )
            if graph_record is None or graph_record["status"] != "ready":
                return None
            if store.get_meta(f"bridge_ack:doorbell_day_{day_index}") is None:
                return None
            raw_graph = graph_record["graph"]
            if not isinstance(raw_graph, Mapping):
                return None
            graph = DailyStoryGraph.from_dict(raw_graph)
            progress = store.get_daily_story_progress(
                day_index, self._story_graph_version()
            )
            if progress is None or progress["status"] == "completed":
                return None
            node = self._story_node(graph, str(progress["current_node_id"]))
            return node.customer_id

    def open_scene(self, request: Mapping[str, Any]) -> ScenePackage:
        if self.daily_story_mode:
            return self._open_daily_story_scene(request)
        with self._lock, WorldStore(self.db_path) as store:
            request_id = str(request["request_id"])
            meta_key = f"bridge_open:{request_id}"
            request_json = json.dumps(
                dict(request), separators=(",", ":"), sort_keys=True
            )
            provider = self.provider_factory()
            engine = self._engine(store, provider)
            legacy_record = False

            with store.transaction():
                prior = store.get_meta(meta_key)
                if prior is not None:
                    record = json.loads(prior)
                    if record.get("request") != request_json:
                        raise BridgeError(
                            409,
                            "request_id_conflict",
                            "request_id was already used with different content",
                        )
                    persisted_scene = record.get("scene")
                    if isinstance(persisted_scene, dict):
                        return ScenePackage.from_dict(persisted_scene)
                    event = self._find_event(store, int(record["event_id"]))
                    issue_tick = int(record["issue_tick"])
                    legacy_record = record.get("dialogue_version") is None
                else:
                    target_tick = store.current_tick + self.advance_minutes
                    if target_tick > store.current_tick:
                        engine.run_until(target_tick)
                    self._ensure_scheduled_public_event(store)
                    events = [
                        item
                        for item in store.list_events()
                        if item["event_type"] not in _NON_NARRATIVE_EVENTS
                    ]
                    if not events:
                        store.append_event(
                            store.current_tick,
                            "world_snapshot",
                            None,
                            payload={"source": "stage_6_bridge"},
                        )
                        events = [store.list_events()[-1]]
                    event = events[-1]
                    issue_tick = store.current_tick
                    record = {
                        "dialogue_version": 2,
                        "event_id": event["event_id"],
                        "issue_tick": issue_tick,
                        "request": request_json,
                        "scene": None,
                    }
                    store.set_meta(
                        meta_key,
                        json.dumps(record, separators=(",", ":"), sort_keys=True),
                    )

            names = {
                agent.agent_id: agent.display_name for agent in store.list_agents()
            }
            if legacy_record:
                scene = scene_dialogue.fallback_scene(event, names, issue_tick)
            else:
                try:
                    scene = self._dialogue.arrival(
                        event, names, issue_tick, engine
                    )
                except BYOKBudgetExceeded as exc:
                    self._report_error("dialogue generation", exc)
                    store.append_event(
                        issue_tick,
                        "dialogue_provider_error",
                        event.get("actor_id"),
                        event.get("target_id"),
                        {
                            "error_type": type(exc).__name__,
                            "source_event_id": event["event_id"],
                        },
                    )
                    raise BridgeError(
                        429,
                        "provider_budget_exhausted",
                        "the configured provider call budget was exhausted",
                    ) from None
                except Exception as exc:
                    self._report_error("dialogue generation", exc)
                    store.append_event(
                        issue_tick,
                        "dialogue_provider_error",
                        event.get("actor_id"),
                        event.get("target_id"),
                        {
                            "error_type": type(exc).__name__,
                            "source_event_id": event["event_id"],
                        },
                    )
                    scene = scene_dialogue.fallback_scene(event, names, issue_tick)

            with store.transaction():
                latest = json.loads(store.get_meta(meta_key) or "{}")
                if latest.get("request") != request_json:
                    raise BridgeError(
                        409,
                        "request_id_conflict",
                        "request_id was already used with different content",
                    )
                persisted_scene = latest.get("scene")
                if isinstance(persisted_scene, dict):
                    return ScenePackage.from_dict(persisted_scene)
                latest["scene"] = scene.to_dict()
                store.set_meta(
                    meta_key,
                    json.dumps(
                        latest,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
                store.set_meta(f"bridge_scene:{scene.scene_id}", event["event_id"])
                store.set_meta(
                    f"bridge_scene_payload:{scene.scene_id}",
                    json.dumps(
                        scene.to_dict(),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            return scene

    def _service_feedback(
        self, order: DrinkOrder, result: ServiceResult, event_id: int,
        scene_id: str, topic: str,
    ) -> ScenePackage:
        if self.experience_mode == "local":
            return local_dialogue.reaction(order, result, event_id, scene_id)
        return scene_dialogue.fallback_reaction(order, result, event_id, scene_id=scene_id, event_topic=topic)

    def _resolve_daily_story_order(
        self,
        store: WorldStore,
        request: Mapping[str, Any],
        source_scene: ScenePackage,
        submission: DrinkSubmission,
        normalized_drink: Mapping[str, Any],
        request_json: str,
        resolution_input: str,
        story_reference: Mapping[str, Any],
    ) -> OrderResolution:
        """Commit the deterministic drink result before optional dialogue AI."""

        order = source_scene.order
        if order is None:
            raise KeyError("story scene did not contain an order")
        day_index = int(story_reference["day_index"])
        arrival_node_id = str(story_reference["node_id"])
        graph_record = store.get_daily_story_graph(day_index, self._story_graph_version())
        if graph_record is None or not isinstance(graph_record["graph"], Mapping):
            raise ValueError("daily story graph was unavailable during order resolution")
        graph = DailyStoryGraph.from_dict(graph_record["graph"])
        arrival = self._story_node(graph, arrival_node_id)
        if arrival.kind is not StoryNodeKind.ARRIVAL_ORDER:
            raise ValueError("story order did not reference an arrival node")
        progress = store.get_daily_story_progress(day_index, self._story_graph_version())
        existing_commit = store.get_story_branch_commit(order.order_id)
        if progress is None or (progress["current_node_id"] != arrival_node_id and existing_commit is None):
            raise BridgeError(409, "story_branch_already_advanced", "the daily story had already advanced past this order")

        request_key = f"bridge_order_request:{request['request_id']}"
        order_key = f"bridge_order:{order.order_id}"
        local_started = monotonic_seconds()
        result: ServiceResult
        service_event_id: int
        income_delta: int
        fallback_scene: ScenePackage
        result_node_id: str
        replay = False
        with store.transaction():
            prior_request = store.get_meta(request_key)
            if prior_request is not None and prior_request != request_json:
                raise BridgeError(409, "request_id_conflict", "request_id was already used with different content")
            prior_order = store.get_meta(order_key)
            if prior_order is not None:
                replay = True
                record = json.loads(prior_order)
                if record.get("resolution_input") != resolution_input:
                    raise BridgeError(409, "order_already_resolved", "the order was already resolved with a different drink")
                result = ServiceResult.from_dict(record["result"])
                service_event_id = int(record["service_event_id"])
                income_delta = int(record["income_delta"])
                fallback_scene = ScenePackage.from_dict(record["scene"])
                result_node_id = dict(arrival.branch_targets)[result.category.value]
                store.set_meta(request_key, request_json)
            else:
                result = evaluate_service(order, submission)
                result_node_id = dict(arrival.branch_targets)[result.category.value]
                result_node = self._story_node(graph, result_node_id)
                if result_node.scene is None:
                    raise ValueError("selected daily result branch had no scene")
                income_delta = service_income(result, submission)
                service_event_id = store.append_event(
                    store.current_tick,
                    "drink_served",
                    order.customer_id,
                    payload={
                        "source_scene_id": source_scene.scene_id,
                        "source_event_id": self._story_source_event_id(graph, arrival),
                        "story_day": day_index,
                        "story_node_id": result_node_id,
                        "order": order.to_dict(),
                        "drink": dict(normalized_drink),
                        "result": result.to_dict(),
                        "income_delta": income_delta,
                    },
                )
                fallback_scene = self._service_feedback(
                    order, result, service_event_id, result_node.scene.scene_id, arrival.topic
                )
                store.record_story_branch_commit(
                    day_index=day_index,
                    generation_version=self._story_graph_version(),
                    order_id=order.order_id,
                    arrival_node_id=arrival_node_id,
                    result_node_id=result_node_id,
                    category=result.category.value,
                    service_event_id=service_event_id,
                    income_delta=income_delta,
                )
                store.advance_daily_story_cursor(day_index, self._story_graph_version(), arrival_node_id, result_node_id)
                total_income = int(store.get_meta("player_shift_income", "0") or 0)
                store.set_meta("player_shift_income", total_income + income_delta)
                record = {
                    "resolution_input": resolution_input,
                    "service_event_id": service_event_id,
                    "result": result.to_dict(),
                    "scene": fallback_scene.to_dict(),
                    "income_delta": income_delta,
                }
                store.set_meta(order_key, json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
                store.set_meta(request_key, request_json)
                store.set_meta(f"bridge_scene:{fallback_scene.scene_id}", service_event_id)
                store.set_meta(f"bridge_scene_payload:{fallback_scene.scene_id}", json.dumps(fallback_scene.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True))
                store.set_meta(f"story_scene_node:{fallback_scene.scene_id}", json.dumps({"day_index": day_index, "node_id": result_node_id}, separators=(",", ":")))

        emit_timing(
            "order_local_committed",
            order_id=order.order_id,
            result_category=result.category.value,
            service_event_id=service_event_id,
            income_delta=income_delta,
            replay=replay,
            elapsed_ms=round((monotonic_seconds() - local_started) * 1000),
        )
        if replay or self.experience_mode == "local" or result.category is ServiceCategory.WRONG:
            return OrderResolution(result, fallback_scene, income_delta)
        reaction_scene = fallback_scene
        provider_started = monotonic_seconds()
        provider_error: Exception | None = None
        event_topic = arrival.topic
        event_reference = narrative.short_event_topic(event_topic)
        try:
            provider = self.provider_factory()
            reaction_scene = self._dialogue.reaction(
                order, result, service_event_id, store.current_tick,
                self._engine(store, provider), scene_id=fallback_scene.scene_id,
                event_topic=event_topic,
                personal_stake=f"{event_reference}仍影响{order.customer_id}今晚的选择",
                unresolved_question=f"{event_reference}接下来会怎样",
            )
        except Exception as exc:
            provider_error = exc
            reaction_scene = fallback_scene
            self._report_error("selected result provider fallback", exc)

        if provider_error is not None:
            with store.transaction():
                store.append_event(
                    store.current_tick,
                    "dialogue_provider_fallback",
                    order.customer_id,
                    payload={
                        "error_type": type(provider_error).__name__,
                        "source_event_id": service_event_id,
                        "order_id": order.order_id,
                        "result_category": result.category.value,
                    },
                )
            emit_timing("order_reaction_fallback", order_id=order.order_id, service_event_id=service_event_id, result_category=result.category.value, error_type=type(provider_error).__name__, elapsed_ms=round((monotonic_seconds() - provider_started) * 1000))
        else:
            with store.transaction():
                latest = json.loads(store.get_meta(order_key) or "{}")
                if latest.get("resolution_input") != resolution_input:
                    raise BridgeError(409, "order_already_resolved", "the order resolution changed while generating dialogue")
                latest["scene"] = reaction_scene.to_dict()
                store.set_meta(order_key, json.dumps(latest, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
                store.set_meta(f"bridge_scene:{reaction_scene.scene_id}", service_event_id)
                store.set_meta(f"bridge_scene_payload:{reaction_scene.scene_id}", json.dumps(reaction_scene.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True))
                store.set_meta(f"story_scene_node:{reaction_scene.scene_id}", json.dumps({"day_index": day_index, "node_id": result_node_id}, separators=(",", ":")))
            emit_timing("order_reaction_ready", order_id=order.order_id, service_event_id=service_event_id, result_category=result.category.value, elapsed_ms=round((monotonic_seconds() - provider_started) * 1000))
        return OrderResolution(result, reaction_scene, income_delta)

    def resolve_order(self, request: Mapping[str, Any]) -> OrderResolution:
        scene_id = str(request["scene_id"])
        order_id = str(request["order_id"])
        raw_drink = request["drink"]
        if not isinstance(raw_drink, Mapping):
            raise ValueError("drink must be an object")
        submission = DrinkSubmission.from_dict(raw_drink)
        normalized_drink = submission.to_dict()
        request_json = json.dumps(
            dict(request), separators=(",", ":"), sort_keys=True
        )
        resolution_input = json.dumps(
            {
                "scene_id": scene_id,
                "order_id": order_id,
                "drink": normalized_drink,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        with self._lock, WorldStore(self.db_path) as store:
            source_event = store.get_meta(f"bridge_scene:{scene_id}")
            try:
                source_event_id = int(source_event or "")
            except ValueError:
                raise KeyError("scene_id was not issued by the bridge") from None
            scene_payload = store.get_meta(f"bridge_scene_payload:{scene_id}")
            if scene_payload is None:
                raise KeyError("scene payload was not issued by the bridge")
            source_scene = ScenePackage.from_dict(json.loads(scene_payload))
            order = source_scene.order
            if order is None or order.order_id != order_id:
                raise KeyError("order_id did not belong to the scene")
            if store.get_meta(f"bridge_ack:{scene_id}") is None:
                raise BridgeError(
                    409,
                    "scene_not_acknowledged",
                    "the order scene must be acknowledged before serving a drink",
                )
            story_reference_json = store.get_meta(f"story_scene_node:{scene_id}")
            if story_reference_json is not None:
                story_reference = json.loads(story_reference_json)
                if not isinstance(story_reference, Mapping):
                    raise ValueError("story scene reference was invalid")
                return self._resolve_daily_story_order(
                    store,
                    request,
                    source_scene,
                    submission,
                    normalized_drink,
                    request_json,
                    resolution_input,
                    story_reference,
                )

            request_key = f"bridge_order_request:{request['request_id']}"
            order_key = f"bridge_order:{order_id}"
            replay = False
            replay_scene: ScenePackage | None = None
            local_started = monotonic_seconds()
            with store.transaction():
                prior_request = store.get_meta(request_key)
                if prior_request is not None and prior_request != request_json:
                    raise BridgeError(
                        409,
                        "request_id_conflict",
                        "request_id was already used with different content",
                    )
                prior_order = store.get_meta(order_key)
                if prior_order is not None:
                    record = json.loads(prior_order)
                    if record.get("resolution_input") != resolution_input:
                        raise BridgeError(
                            409,
                            "order_already_resolved",
                            "the order was already resolved with a different drink",
                        )
                    result = ServiceResult.from_dict(record["result"])
                    service_event_id = int(record["service_event_id"])
                    persisted_scene = record.get("scene")
                    store.set_meta(request_key, request_json)
                    if isinstance(persisted_scene, dict):
                        replay = True
                        replay_scene = ScenePackage.from_dict(persisted_scene)
                else:
                    result = evaluate_service(order, submission)
                    service_event_id = store.append_event(
                        store.current_tick,
                        "drink_served",
                        order.customer_id,
                        payload={
                            "source_scene_id": scene_id,
                            "source_event_id": source_event_id,
                            "order": order.to_dict(),
                            "drink": normalized_drink,
                            "result": result.to_dict(),
                        },
                    )
                    record = {
                        "resolution_input": resolution_input,
                        "service_event_id": service_event_id,
                        "result": result.to_dict(),
                        "scene": None,
                    }
                    store.set_meta(
                        order_key,
                        json.dumps(
                            record,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    )
                    store.set_meta(request_key, request_json)

            emit_timing(
                "order_local_committed",
                order_id=order.order_id,
                result_category=result.category.value,
                service_event_id=service_event_id,
                income_delta=0,
                replay=replay,
                elapsed_ms=round((monotonic_seconds() - local_started) * 1000),
            )
            if replay_scene is not None:
                return OrderResolution(result, replay_scene)

            provider_started = monotonic_seconds()
            provider_error: Exception | None = None
            try:
                provider = self.provider_factory()
                engine = self._engine(store, provider)
                reaction = self._dialogue.reaction(
                    order,
                    result,
                    service_event_id,
                    store.current_tick,
                    engine,
                )
            except Exception as exc:
                provider_error = exc
                self._report_error("drink reaction generation", exc)
                store.append_event(
                    store.current_tick,
                    "dialogue_provider_error",
                    order.customer_id,
                    payload={
                        "error_type": type(exc).__name__,
                        "source_event_id": service_event_id,
                        "order_id": order.order_id,
                        "result_category": result.category.value,
                    },
                )
                reaction = scene_dialogue.fallback_reaction(order, result, service_event_id)

            with store.transaction():
                latest = json.loads(store.get_meta(order_key) or "{}")
                if latest.get("resolution_input") != resolution_input:
                    raise BridgeError(
                        409,
                        "order_already_resolved",
                        "the order resolution changed while generating dialogue",
                    )
                persisted_scene = latest.get("scene")
                if isinstance(persisted_scene, dict):
                    return OrderResolution(
                        result, ScenePackage.from_dict(persisted_scene)
                    )
                latest["scene"] = reaction.to_dict()
                store.set_meta(
                    order_key,
                    json.dumps(
                        latest,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
                store.set_meta(
                    f"bridge_scene:{reaction.scene_id}", service_event_id
                )
                store.set_meta(
                    f"bridge_scene_payload:{reaction.scene_id}",
                    json.dumps(
                        reaction.to_dict(),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                )
            emit_timing(
                "order_reaction_fallback" if provider_error is not None else "order_reaction_ready",
                order_id=order.order_id,
                result_category=result.category.value,
                service_event_id=service_event_id,
                error_type=type(provider_error).__name__ if provider_error is not None else None,
                elapsed_ms=round((monotonic_seconds() - provider_started) * 1000),
            )
            return OrderResolution(result, reaction)

    def ack_scene(self, request: Mapping[str, Any]) -> None:
        scene_id = str(request["scene_id"])
        with self._lock, WorldStore(self.db_path) as store:
            issued = store.get_meta(f"bridge_scene:{scene_id}")
            ambient = issued == "ambient"
            if ambient:
                event_id = 0
            else:
                try:
                    event_id = int(issued or "")
                except ValueError:
                    raise KeyError("scene_id was not issued by the bridge") from None
                exists = any(
                    event["event_id"] == event_id for event in store.list_events()
                )
                if not exists:
                    raise KeyError("scene_id was not issued by the bridge")
            scene_payload = store.get_meta(f"bridge_scene_payload:{scene_id}")
            if scene_payload is None:
                raise KeyError("scene payload was not issued by the bridge")
            scene = ScenePackage.from_dict(json.loads(scene_payload))
            expected_outcome = (
                "order_started" if scene.order is not None else "continued_in_bar"
            )
            if request["outcome"] != expected_outcome:
                raise BridgeError(
                    409,
                    "scene_outcome_mismatch",
                    "scene acknowledgement did not match its interaction",
                )
            ack_key = f"bridge_ack:{scene_id}"
            request_key = f"bridge_ack_request:{request['request_id']}"
            request_json = json.dumps(
                dict(request), separators=(",", ":"), sort_keys=True
            )
            story_reference_json = store.get_meta(
                f"story_scene_node:{scene_id}"
            )
            with store.transaction():
                prior_request = store.get_meta(request_key)
                if prior_request is not None and prior_request != request_json:
                    raise BridgeError(
                        409,
                        "request_id_conflict",
                        "request_id was already used with different content",
                    )
                if store.get_meta(ack_key) is not None:
                    store.set_meta(request_key, request_json)
                    return
                if story_reference_json is not None:
                    story_reference = json.loads(story_reference_json)
                    if not isinstance(story_reference, Mapping):
                        raise ValueError("story scene reference was invalid")
                    day_index = int(story_reference["day_index"])
                    node_id = str(story_reference["node_id"])
                    graph_record = store.get_daily_story_graph(
                        day_index, self._story_graph_version()
                    )
                    if graph_record is None or not isinstance(
                        graph_record["graph"], Mapping
                    ):
                        raise ValueError("daily story graph was missing during ack")
                    graph = DailyStoryGraph.from_dict(graph_record["graph"])
                    node = self._story_node(graph, node_id)
                    if node.kind is StoryNodeKind.RESULT_DIALOGUE:
                        merge = self._story_node(graph, str(node.next_node_id))
                        store.advance_daily_story_cursor(
                            day_index,
                            self._story_graph_version(),
                            node_id,
                            merge.next_node_id,
                        )
                        next_node_id = merge.next_node_id or ""
                        if next_node_id.endswith("customer_3_arrival"):
                            store.set_meta(
                                f"break_pending_day_{day_index}",
                                "1",
                            )
                    elif node.kind is StoryNodeKind.INTERLUDE:
                        store.advance_daily_story_cursor(
                            day_index,
                            self._story_graph_version(),
                            node_id,
                            node.next_node_id,
                        )
                if scene_id.startswith("settlement_day_"):
                    try:
                        completed_day = int(scene_id.removeprefix("settlement_day_"))
                    except ValueError:
                        raise ValueError("settlement scene day was invalid") from None
                    current_day = int(store.get_meta("current_story_day", "1") or 1)
                    if completed_day != current_day:
                        # A room transition can destroy the GameMaker bridge
                        # immediately after the settlement text.  On the next
                        # prepare request the completed cursor is recovered
                        # and current_story_day is advanced before this stale
                        # acknowledgement arrives.  Treat that exact
                        # already-completed settlement as idempotent success;
                        # unrelated day mismatches remain hard failures.
                        recovered_day = int(
                            store.get_meta("last_completed_story_day", "0") or 0
                        )
                        if (
                            completed_day + 1 == current_day
                            and recovered_day == completed_day
                        ):
                            ack_event_id = store.append_event(
                                store.current_tick,
                                "player_scene_ack",
                                None,
                                payload={
                                    "scene_id": scene_id,
                                    "client_session_id": request["client_session_id"],
                                    "outcome": request["outcome"],
                                    "recovered": True,
                                },
                            )
                            store.set_meta(ack_key, ack_event_id)
                            store.set_meta(request_key, request_json)
                            return
                        raise BridgeError(
                            409,
                            "story_day_mismatch",
                            "the settlement did not match the current story day",
                        )
                    self._commit_settlement(store, completed_day)
                if scene_id.startswith("break_day_"):
                    try:
                        break_day = int(scene_id.removeprefix("break_day_"))
                    except ValueError:
                        raise ValueError("break scene day was invalid") from None
                    store.set_meta(f"break_pending_day_{break_day}", "0")
                if scene_id.startswith("music_selection_day_"):
                    try:
                        music_day = int(scene_id.removeprefix("music_selection_day_"))
                    except ValueError:
                        raise ValueError("music selection day was invalid") from None
                    store.set_meta(f"music_selected_day_{music_day}", "1")
                if not ambient:
                    self._remember_generated_dialogue(store, scene, event_id)
                transcript_lines = [
                    {
                        "line_id": line.line_id,
                        "speaker_id": line.speaker_id or "",
                        "text": line.text,
                    }
                    for line in scene.lines
                ]
                story_day = self._story_day_for_scene(scene_id)
                self._persist_dialogue_transcript(
                    store,
                    story_day=story_day,
                    scene_id=scene_id,
                    lines=transcript_lines,
                )
                emit_dialogue_transcript(story_day, scene_id, transcript_lines)
                ack_event_id = store.append_event(
                    store.current_tick,
                    "player_scene_ack",
                    None,
                    payload={
                        "scene_id": scene_id,
                        "client_session_id": request["client_session_id"],
                        "outcome": request["outcome"],
                        **(
                            {"music_source": str(request["music_source"])}
                            if scene_id.startswith("music_selection_day_")
                            and request.get("music_source") is not None
                            else {}
                        ),
                    },
                )
                store.set_meta(ack_key, ack_event_id)
                store.set_meta(request_key, request_json)

    def complete_paired_save(
        self, world_day: int, last_completed_story_day: int
    ) -> None:
        """Accept Stage 10 save callbacks without making saving a day gate."""

        with self._lock, WorldStore(self.db_path) as store, store.transaction():
            current_day = int(store.get_meta("current_story_day", "1") or 1)
            completed_day = int(store.get_meta("last_completed_story_day", "0") or 0)
            if current_day == world_day and completed_day == last_completed_story_day:
                self._release_legacy_save_gate(store)
