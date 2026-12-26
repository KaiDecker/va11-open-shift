"""Bridge adapter that exposes persistent Agent world events as safe scenes."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from . import event_ledger, narrative, scene_dialogue, scene_history, shift_flow, story_sources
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
from .diagnostics import emit_timing, monotonic_seconds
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
from .order_service import commit_order, publish_reaction, visit_order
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
    customer_phase,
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

    def _event_provider(self, day: int) -> tuple[ModelProvider | None, Exception | None]:
        try:
            return self.provider_factory(), None
        except Exception as exc:
            self._report_error("world event provider unavailable", exc)
            emit_timing("world_event_generation_fallback", day=day, error_type=type(exc).__name__)
            return None, exc

    def prepare_story_day(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Prepare only deterministic day metadata; dialogue is on-demand."""

        with self._lock, WorldStore(self.db_path) as store:
            with store.transaction():
                day_index = shift_flow.resume_day(store)
            self._migrate_story_day(store, day_index)
            self._ensure_city_event_chain(store, day_index)
            # Without prefetch, only the first visit can request today's provider news.
            event_provider = None
            if (
                not self.prefetch_days and self.experience_mode == "agent"
                and store.get_daily_story_progress(day_index, self._story_graph_version()) is None
            ):
                event_provider, _ = self._event_provider(day_index)
            self._ensure_scheduled_public_event(store, event_provider, day=day_index)
            shift_phase = store.get_meta("shift_phase", _SHIFT_PHASE_PLAYING)
            last_completed_story_day = int(
                store.get_meta("last_completed_story_day", "0") or 0
            )
            opening_seen = (
                store.get_meta(f"bridge_ack:opening_day_{day_index}") is not None
            )
        self.prepare_daily_story_skeleton(day_index)
        if self.prefetch_days:
            self._prefetch.start(day_index + 1, partial(self._prepare_graph, mode="prefetch"))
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
            shift_phase = customer_phase(index)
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
        self, store: WorldStore, graph: DailyStoryGraph, *, claim: bool = False,
    ) -> DailyStoryGraph:
        """Keep the first playable graph and its cursor, even on a late reply."""
        with store.transaction():
            if claim:
                record = store.begin_daily_story_graph(
                    graph.day_index, graph.generation_version, graph.source_tick, graph.source_event_ids,
                )
            else:
                record = store.get_daily_story_graph(graph.day_index, graph.generation_version)
            cached = self._ready_graph(record)
            if cached is not None:
                return cached
            store.complete_daily_story_graph(
                graph.day_index, graph.generation_version, graph.to_dict()
            )
            return graph

    def prepare_daily_story_skeleton(self, day_index: int) -> DailyStoryGraph:
        """The foreground must always be able to start without a provider."""
        return self._prepare_graph(day_index, mode="skeleton")

    def prepare_daily_story_graph(self, day_index: int) -> DailyStoryGraph:
        """Explicit draft generation, including hypothetical drink responses."""
        return self._prepare_graph(day_index, mode="draft")

    def _prepare_graph(
        self, day: int, *, mode: Literal["skeleton", "prefetch", "draft"],
    ) -> DailyStoryGraph:
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise ValueError("day_index must be a positive integer")
        if self.experience_mode == "local":
            mode = "skeleton"
        foreground = mode == "skeleton"
        version = self._story_graph_version()
        started = monotonic_seconds()
        if not foreground:
            emit_timing("story_graph_start", day=day)
        lock = self._lock if foreground else self._provider_generation_lock
        with lock, WorldStore(self.db_path) as store:
            self._ensure_city_event_chain(store, day)
            self._migrate_story_day(store, day)
            record = store.get_daily_story_graph(day, version)
            cached = self._ready_graph(record)
            if cached is not None:
                if not foreground:
                    emit_timing(
                        "story_graph_ready_cached", day=day, elapsed_ms=round((monotonic_seconds() - started) * 1000),
                    )
                return cached

            if record is None or foreground:
                self._engine(store, MockProvider())
                self._ensure_day_one_public_events(store, day)
                event_ledger.ensure_character_story_events(store, day)
            provider, provider_error = (None, None) if foreground else self._event_provider(day)
            # Select news before taking the snapshot. A retry must reuse its original sources.
            self._ensure_scheduled_public_event(store, provider, day=day)
            if record is None:
                tick = store.current_tick
                events = story_sources.daily_sources(store, day)
            else:
                tick = int(record["source_tick"])
                events = tuple(self._find_event(store, event_id) for event_id in record["source_event_ids"])
            names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
            if foreground:
                graph = self._build_daily_story_graph(store, day, tick, events, names)
                # Claim and publish together, without exposing a partial foreground graph.
                graph = self._publish_daily_story_graph(store, graph, claim=True)
                emit_timing("story_skeleton_ready", day=day, customer_count=len(events))
                return graph

            source_ids = tuple(int(event["event_id"]) for event in events)
            cached = self._ready_graph(store.begin_daily_story_graph(day, version, tick, source_ids))
            if cached is not None:
                return cached
            try:
                if provider_error is not None and not (self.prefetch_days and self.allow_provider_fallback):
                    raise provider_error
                # Prefetch selects tomorrow's news and orders only. Dialogue needs live memories.
                engine = self._engine(store, provider) if mode == "draft" and provider is not None else None
                try:
                    graph = self._build_daily_story_graph(store, day, tick, events, names, engine)
                except BYOKError as exc:
                    if not self.allow_provider_fallback:
                        raise
                    self._report_error("daily story provider fallback", exc)
                    emit_timing("story_graph_provider_fallback", day=day, error_type=type(exc).__name__)
                    graph = self._build_daily_story_graph(store, day, tick, events, names)
                graph = self._publish_daily_story_graph(store, graph)
                emit_timing(
                    "story_graph_ready", day=day, customer_count=len(events),
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                return graph
            except Exception as exc:
                with store.transaction():
                    cached = self._ready_graph(store.get_daily_story_graph(day, version))
                    if cached is not None:
                        return cached
                    store.fail_daily_story_graph(day, version, type(exc).__name__)
                emit_timing(
                    "story_graph_error", day=day, error_type=type(exc).__name__,
                    elapsed_ms=round((monotonic_seconds() - started) * 1000),
                )
                self._report_error("daily story graph generation", exc)
                raise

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
    def _find_event(store: WorldStore, event_id: int) -> dict[str, Any]:
        event = store.get_event(event_id)
        if event is None:
            raise ValueError("persisted bridge event was missing")
        return event

    _remember_generated_dialogue = staticmethod(scene_history.remember_dialogue)
    _persist_dialogue_transcript = staticmethod(scene_history.persist_transcript)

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
        if break_pending and (
            progress is None
            or progress["status"] != "active"
            or progress["current_node_id"] != graph.break_arrival_id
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
        self, store: WorldStore, graph: DailyStoryGraph, node: StoryGraphNode, event_id: int,
    ) -> ScenePackage:
        """Only the selected arrival may request fresh provider dialogue."""
        day = graph.day_index
        draft = node.scene
        assert draft is not None
        order, reminder = visit_order(store, graph, node)
        if reminder and self.experience_mode == "agent":
            order = replace(order, display_text=reminder + order.display_text)
        event = story_sources.with_public_context(
            self._find_event(store, event_id), story_sources.public_event_for_day(store, day)
        )
        names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
        try:
            engine = None if self.experience_mode == "local" else self._engine(store, self.provider_factory())
            generated = self._dialogue.arrival(
                event, names, store.current_tick, engine,
                scene_id=draft.scene_id, order=order, shift_phase=graph.shift_phase(node),
                reminder=reminder,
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
                event, names, store.current_tick, scene_id=draft.scene_id, order=order,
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
            scene = self._arrival_scene(store, graph, node, event_id)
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
            shift_flow.release_legacy_save_gate(store)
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
                scene_history.record_scene(store, key, record, scene, source)
                if "story_node_id" in record:
                    store.set_meta_record(
                        f"story_scene_node:{scene.scene_id}", day_index=day, node_id=record["story_node_id"],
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
                scene_history.record_scene(store, meta_key, latest, scene, event["event_id"])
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
                    scene_id=resolution.scene.scene_id, event_topic=served.topic, shift_phase=served.shift_phase,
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
        with self._lock, WorldStore(self.db_path) as store:
            shift_flow.acknowledge(store, request, self._story_graph_version())

    def complete_paired_save(
        self, world_day: int, last_completed_story_day: int
    ) -> None:
        """Accept Stage 10 save callbacks without making saving a day gate."""

        with self._lock, WorldStore(self.db_path) as store, store.transaction():
            current_day = int(store.get_meta("current_story_day", "1") or 1)
            completed_day = int(store.get_meta("last_completed_story_day", "0") or 0)
            if current_day == world_day and completed_day == last_completed_story_day:
                shift_flow.release_legacy_save_gate(store)
