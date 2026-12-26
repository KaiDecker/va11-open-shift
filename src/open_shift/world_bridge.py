"""Bridge adapter that exposes persistent Agent world events as safe scenes."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import event_ledger, narrative, scene_dialogue, story_sources
from .bridge import (
    BridgeError,
    OrderResolution,
    SPEAKER_PORTRAITS,
    SceneLine,
    ScenePackage,
)
from .byok import BYOKBudgetExceeded, BYOKError
from .event_schedule import (
    SCHEDULED_PUBLIC_EVENT_VERSION as SCHEDULED_PUBLIC_EVENT_VERSION,
    _SCHEDULED_PUBLIC_EVENTS as _SCHEDULED_PUBLIC_EVENTS,
    select_scheduled_public_event as select_scheduled_public_event,
)
from .diagnostics import emit_dialogue_transcript, emit_timing, monotonic_seconds
from .drinks import (
    AlcoholRequirement,
    DrinkOrder,
    ServiceCategory,
    ServiceResult,
    daily_order_for_customer,
)
from .engine import SimulationEngine
from .models import DAY_MINUTES
from .narrative import NarrativePerspective as NarrativePerspective
from .order_service import commit_order, publish_reaction
from .providers import ModelProvider, MockProvider
from .scenario import create_demo_world
from .store import WorldStore, story_day_for_scene
from .story_prefetch import StoryPrefetch
from .world_events import PublicWorldEvent
from .story_graph import (
    DAILY_STORY_GRAPH_VERSION,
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
        self._events = event_ledger.EventLedger(seed, self._story_graph_version(), self._report_error)
        self._dialogue = scene_dialogue.SceneDialogue(experience_mode, self._report_error)
        self._lock = threading.RLock()
        # Only provider-backed builds serialize behind network I/O. Scene
        # requests and the worker registry must never take that lock.
        self._provider_generation_lock = threading.Lock()
        self._prefetch = StoryPrefetch(self.db_path, self._story_graph_version(), self._report_error)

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
        with self._lock, WorldStore(self.db_path) as store:
            return event_ledger.publish(store, event)

    def tablet_feed(self, request: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock, WorldStore(self.db_path) as store:
            return story_sources.tablet_feed(store, request.get("limit", 5))

    _ensure_city_event_chain = staticmethod(event_ledger.ensure_city_event_chain)
    _ensure_day_one_public_events = staticmethod(event_ledger.ensure_day_one_public_events)
    _daily_source_events = staticmethod(story_sources.select_sources)

    def _ensure_scheduled_public_event(
        self, store: WorldStore, provider: Any = None, *, day: int | None = None,
    ) -> None:
        if day is None:
            day = int(store.get_meta("current_story_day", "1") or 1)
        self._events.ensure_scheduled(store, day, provider)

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
            self._prefetch.start(day_index + 1, self.prepare_daily_story_graph)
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
        public_event = story_sources.public_event_for_day(store, day_index)
        for index, event in enumerate(events, start=1):
            event = story_sources.with_public_context(event, public_event)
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
            event_ledger.ensure_character_story_events(store, day_index)
            self._ensure_scheduled_public_event(store, day=day_index)
            if record is None:
                source_events = story_sources.daily_sources(store, day_index)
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
                event_ledger.ensure_character_story_events(store, day_index)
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
                source_events = story_sources.daily_sources(store, day_index)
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
        source_event = store.get_event(source_event_id)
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
        receipt_key = f"dialogue_transcript:{scene_id}"
        if store.get_meta(receipt_key) is not None:
            return
        # Repair a missing legacy receipt without duplicating the displayed lines.
        if not store.has_transcript(scene_id, story_day, lines):
            store.append_event(store.current_tick, "dialogue_transcript", None, payload=payload)
        store.set_meta_record(receipt_key, **payload)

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

    def wait_for_background_generation(self, timeout_seconds: float = 5.0) -> None:
        self._prefetch.wait(timeout_seconds)

    def _pre_opening_scene(self, store: WorldStore, graph: DailyStoryGraph) -> ScenePackage:
        day = graph.day_index
        key = self._materialized_scene_key(f"pre_opening_day_{day}")
        cached = store.meta_record(key)
        if cached:
            try:
                return ScenePackage.from_dict(cached)
            except (TypeError, ValueError):
                pass
        if self.experience_mode == "local":
            scene = scene_dialogue.local_pre_opening_scene(day)
        else:
            # Use the same customer source that was frozen when the shift was built.
            source = self._find_event(store, graph.source_event_ids[0])
            event = story_sources.with_public_context(source, story_sources.public_event_for_day(store, day))
            names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
            try:
                provider = self.provider_factory()
                scene = self._dialogue.pre_opening(
                    day, event, names, store.current_tick, self._engine(store, provider), provider,
                )
            except Exception as exc:
                if not self.allow_provider_fallback:
                    raise
                self._report_error("pre-opening dialogue provider fallback", exc)
                fallback = MockProvider()
                scene = self._dialogue.pre_opening(
                    day, event, names, store.current_tick, self._engine(store, fallback), fallback,
                )
        store.set_meta_record(key, **scene.to_dict())
        return scene

    def _pending_interlude(
        self, store: WorldStore, graph: DailyStoryGraph, progress: Mapping[str, Any] | None,
    ) -> ScenePackage | None:
        day_index = graph.day_index
        # Clear stale client hand-off markers before any opening gate can
        # return a scene. Older acceptance databases may retain this flag
        # even though the cursor is not at customer three anymore.
        break_pending_key = f"break_pending_day_{day_index}"
        break_pending = store.get_meta(break_pending_key) == "1"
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
        for kind in ("opening", "doorbell"):
            scene = self._ambient_scene(day_index, kind)
            if store.get_meta(f"bridge_ack:{scene.scene_id}") is None:
                return scene
        # A mode change must not play the same opening twice.
        if all(store.get_meta(f"bridge_ack:pre_opening_day_{day_index}{suffix}") is None
               for suffix in ("", "_local")):
            emit_timing("daily_flow_gate", day=day_index, gate="pre_opening")
            return self._pre_opening_scene(store, graph)
        for kind in ("music_selection", "break"):
            if kind == "break" and not break_pending:
                continue
            scene = self._daily_interlude_scene(day_index, kind)
            if store.get_meta(f"bridge_ack:{scene.scene_id}") is None:
                emit_timing("daily_flow_gate", day=day_index, gate=kind)
                return scene
        if progress is None:
            raise ValueError("daily story progress was missing")
        if progress["status"] == "completed":
            closing = self._ambient_scene(day_index, "closing")
            if store.get_meta(f"bridge_ack:{closing.scene_id}") is None:
                return closing
            income = int(store.get_meta("player_shift_income", "0") or 0)
            return self._settlement_scene(day_index, income)
        return None

    def _arrival_scene(
        self, store: WorldStore, day: int, event_id: int, draft: ScenePackage,
    ) -> ScenePackage:
        """Only the selected arrival may request fresh provider dialogue."""
        event = story_sources.with_public_context(
            self._find_event(store, event_id), story_sources.public_event_for_day(store, day)
        )
        names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
        try:
            engine = None if self.experience_mode == "local" else self._engine(store, self.provider_factory())
            generated = self._dialogue.arrival(
                event, names, store.current_tick, engine,
                scene_id=draft.scene_id, order=draft.order,
                validation_fallback_reporter=lambda reason: self._record_scene_validation_fallback(
                    store, scene_id=draft.scene_id, source_event_id=event_id, story_day=day, reason=reason,
                ),
            )
        except Exception as exc:
            if self.experience_mode == "local" or not self.allow_provider_fallback:
                raise
            self._report_error("arrival dialogue provider fallback", exc)
            store.append_event(
                store.current_tick, "dialogue_provider_fallback", event.get("actor_id"), event.get("target_id"),
                {"error_type": type(exc).__name__, "source_event_id": event_id,
                 "story_day": day, "scene_id": draft.scene_id},
            )
            generated = scene_dialogue.fallback_scene(
                event, names, store.current_tick, scene_id=draft.scene_id, order=draft.order,
            )
        if generated.order is None or draft.order is None:
            raise ValueError("generated arrival did not contain an order")
        return generated

    def _playable_scene(
        self, store: WorldStore, graph: DailyStoryGraph, node: StoryGraphNode,
    ) -> tuple[ScenePackage, int | str]:
        draft = node.scene
        if draft is None:
            raise ValueError("daily story cursor did not reference a playable scene")
        if node.kind is StoryNodeKind.INTERLUDE:
            return draft, "ambient"
        key = self._materialized_scene_key(draft.scene_id)
        cached = store.get_meta(key)
        if node.kind is StoryNodeKind.ARRIVAL_ORDER:
            event_id = graph.source_event_id(node)
            if cached is not None:
                return ScenePackage.from_dict(json.loads(cached)), event_id
            scene = self._arrival_scene(store, graph.day_index, event_id, draft)
            store.set_meta_record(key, **scene.to_dict())
            return scene, event_id

        if node.kind is not StoryNodeKind.RESULT_DIALOGUE:
            raise ValueError("daily story cursor did not reference a playable scene")
        commit = store.get_story_result_commit(graph.day_index, graph.generation_version, node.node_id)
        if commit is None:
            raise ValueError("daily result node had no committed branch")
        event_id = commit["service_event_id"]
        if cached is not None:
            return ScenePackage.from_dict(json.loads(cached)), event_id
        # Result drafts describe hypothetical drinks. Replay what was actually
        # served, or restate that outcome if the player switched modes.
        order_id = commit["order_id"]
        receipt = json.loads(store.get_meta(f"bridge_order:{order_id}") or "{}")
        if receipt.get("scene") and order_id.endswith("_local") == (self.experience_mode == "local"):
            return ScenePackage.from_dict(receipt["scene"]), event_id
        served = self._find_event(store, event_id)["payload"]
        scene = self._dialogue.feedback(
            DrinkOrder.from_dict(served["order"]), ServiceResult.from_dict(served["result"]),
            event_id, draft.scene_id, node.topic,
        )
        return scene, event_id

    def _open_daily_story_scene(self, request: Mapping[str, Any]) -> ScenePackage:
        with WorldStore(self.db_path) as day_store:
            day = int(day_store.get_meta("current_story_day", "1") or 1)
        self.prepare_daily_story_skeleton(day)
        key = f"bridge_open:{request['request_id']}"
        request_json = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
        version = self._story_graph_version()
        with self._lock, WorldStore(self.db_path) as store:
            self._release_legacy_save_gate(store)
            self._ensure_scheduled_public_event(store)
            prior = store.get_meta(key)
            if prior is not None:
                record = json.loads(prior)
                if record.get("request") != request_json:
                    raise BridgeError(409, "request_id_conflict", "request_id was already used with different content")
                if isinstance(record.get("scene"), dict):
                    return ScenePackage.from_dict(record["scene"])

            graph = self._ready_graph(store.get_daily_story_graph(day, version))
            if graph is None:
                raise BridgeError(503, "story_skeleton_unavailable", "the local story skeleton could not be prepared")
            progress = store.get_daily_story_progress(day, version)
            scene = self._pending_interlude(store, graph, progress)
            source: int | str = "ambient"
            record = {"dialogue_version": 3, "request": request_json}
            if scene is None:
                assert progress is not None
                node = graph.node(str(progress["current_node_id"]))
                scene, source = self._playable_scene(store, graph, node)
                record.update(story_day=day, story_node_id=node.node_id)

            with store.transaction():
                self._record_scene(store, key, record, scene, source)
                if "story_node_id" in record:
                    store.set_meta_record(
                        f"story_scene_node:{scene.scene_id}", day_index=day, node_id=record["story_node_id"],
                    )
            return scene

    @staticmethod
    def _record_scene(
        store: WorldStore, key: str, record: dict[str, Any], scene: ScenePackage, source: int | str,
    ) -> None:
        payload = scene.to_dict()
        record["scene"] = payload
        store.set_meta_record(key, **record)
        store.set_meta(f"bridge_scene:{scene.scene_id}", source)
        store.set_meta_record(f"bridge_scene_payload:{scene.scene_id}", **payload)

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
            node = graph.node(str(progress["current_node_id"]))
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
                    day = int(store.get_meta("current_story_day", "1") or 1)
                    event = next((
                        item for item in story_sources.visible_events(store, day, newest_first=True)
                        if item["event_type"] not in _NON_NARRATIVE_EVENTS
                    ), None)
                    if event is None:
                        event_id = store.append_event(
                            store.current_tick, "world_snapshot", None, payload={"source": "stage_6_bridge"},
                        )
                        event = self._find_event(store, event_id)
                    issue_tick = store.current_tick
                    record = {
                        "dialogue_version": 2,
                        "event_id": event["event_id"],
                        "issue_tick": issue_tick,
                        "request": request_json,
                        "scene": None,
                    }
                    store.set_meta_record(meta_key, **record)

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
                self._record_scene(store, meta_key, latest, scene, event["event_id"])
            return scene

    def resolve_order(self, request: Mapping[str, Any]) -> OrderResolution:
        """Settle once, then optionally improve the dialogue outside the transaction."""
        with self._lock, WorldStore(self.db_path) as store:
            started = monotonic_seconds()
            with store.transaction():
                served = commit_order(store, request, self._story_graph_version(), self._dialogue)
            resolution = served.resolution
            result = resolution.result
            details = {
                "order_id": served.order.order_id,
                "service_event_id": served.event_id,
                "result_category": result.category.value,
            }
            emit_timing(
                "order_local_committed", **details, income_delta=resolution.income_delta,
                replay=served.replay, elapsed_ms=round((monotonic_seconds() - started) * 1000),
            )
            if served.replay or self.experience_mode == "local":
                return resolution
            daily = served.topic is not None
            if daily and result.category is ServiceCategory.WRONG:
                return resolution

            started = monotonic_seconds()
            try:
                topic = narrative.short_event_topic(served.topic) if daily else None
                scene = self._dialogue.reaction(
                    served.order, result, served.event_id, store.current_tick,
                    self._engine(store, self.provider_factory()),
                    scene_id=resolution.scene.scene_id, event_topic=served.topic,
                    personal_stake=f"{topic}仍影响{served.order.customer_id}今晚的选择" if daily else None,
                    unresolved_question=f"{topic}接下来会怎样" if daily else None,
                )
            except Exception as exc:
                self._report_error("selected result provider fallback" if daily else "drink reaction generation", exc)
                store.append_event(
                    store.current_tick,
                    "dialogue_provider_fallback" if daily else "dialogue_provider_error",
                    served.order.customer_id,
                    payload={
                        "error_type": type(exc).__name__,
                        "source_event_id": served.event_id,
                        "order_id": served.order.order_id,
                        "result_category": result.category.value,
                    },
                )
                emit_timing(
                    "order_reaction_fallback", **details, error_type=type(exc).__name__,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                return resolution

            with store.transaction():
                updated = publish_reaction(store, served, scene)
            emit_timing(
                "order_reaction_ready", **details,
                elapsed_ms=round((monotonic_seconds() - started) * 1000),
            )
            return updated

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
                if store.get_event(event_id) is None:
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
                    node = graph.node(node_id)
                    if node.kind is StoryNodeKind.RESULT_DIALOGUE:
                        merge = graph.node(str(node.next_node_id))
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
