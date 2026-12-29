from __future__ import annotations

import copy
import json
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from open_shift import narrative, off_duty, scene_dialogue, story_sources
from open_shift.dialogue import (
    DialogueLineDraft,
    DialogueTurnContext,
    PlayerDialogueTurnContext,
    dialogue_observation,
    player_dialogue_observation,
)
from open_shift.bridge import BridgeError, OrderResolution, SceneLine, ScenePackage
from open_shift.byok import BYOKTransportError
from open_shift.drinks import AlcoholRequirement, DRINK_RECIPES, DrinkOrder, ServiceCategory, ServiceResult
from open_shift.engine import SimulationEngine
from open_shift.models import DAY_MINUTES, DecisionContext, Memory, AgentState
from open_shift.paired_saves import PairedSaveManager
from open_shift.providers import MockProvider
from open_shift.scenario import create_demo_world
from open_shift.store import ServedVisit, WorldStore
from open_shift.story_graph import (
    DAILY_STORY_GRAPH_VERSION,
    MAX_DAILY_CUSTOMERS,
    DailyStoryGraph,
    StoryNodeKind,
)
from open_shift.world_bridge import WorldSceneService
from open_shift.world_events import CODE_OWNED_DAY_ONE_EVENTS, PublicWorldEvent


class RecordingProvider:
    def __init__(self) -> None:
        self.policy = MockProvider()
        self.dialogue_calls = 0
        self.player_calls = 0
        self.dialogue_contexts: list[DialogueTurnContext] = []
        self.player_contexts: list[PlayerDialogueTurnContext] = []

    def decide(self, context: DecisionContext):
        return self.policy.decide(context)

    def generate_dialogue_line(
        self, context: DialogueTurnContext
    ) -> DialogueLineDraft:
        self.dialogue_calls += 1
        self.dialogue_contexts.append(context)
        beat = "这件事今晚得说清楚。" if context.turn_index == 0 else "我还没拿定主意。"
        return DialogueLineDraft("neutral", f"{self._anchor(context)}，{beat}")

    def generate_player_dialogue_line(
        self, context: PlayerDialogueTurnContext
    ) -> DialogueLineDraft:
        self.player_calls += 1
        self.player_contexts.append(context)
        beat = {1: "你接着说。", 3: "你想怎么做？", 5: "慢慢想，我先调酒。"}[context.turn_index]
        return DialogueLineDraft("neutral", f"{self._anchor(context)}？{beat}")

    @staticmethod
    def _anchor(context: DialogueTurnContext | PlayerDialogueTurnContext) -> str:
        direction = context.scene_direction
        topic = direction.event_topic if direction is not None else ""
        match = re.search(r"[\u4e00-\u9fff]{2,}", topic)
        return match.group(0)[:12] if match else "今晚"


class DailyStoryGraphTests(unittest.TestCase):
    def test_dialogue_memory_hint_preserves_private_source_and_budget(self) -> None:
        context = DecisionContext(
            tick=1800,
            seed=7,
            actor=AgentState("alma", "Alma", "va11_hall_a", 100, 0.1, "steady", 480),
            agents=(),
            relationships=(),
            goals=(),
            locations=(),
            memories=(
                Memory(1, 1, 1200, 0.9, "她答应明早再确认路线。", ("route",), "direct", 0.95, "private"),
                Memory(2, 2, 1300, 0.7, "有人提到诊所延长了夜间接诊。", ("clinic",), "heard", 0.8, "participants"),
            ),
        )
        hint = scene_dialogue.dialogue_memory_hint(context)
        self.assertIn("我亲自经历过：她答应明早再确认路线。", hint)
        self.assertIn("我听人提过：有人提到诊所延长了夜间接诊。", hint)
        self.assertLessEqual(len(hint), 360)

    def test_selected_public_event_is_joined_to_character_dialogue_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, advance_minutes=0)
            service.publish_public_world_event(
                PublicWorldEvent(
                    "day_one_public_transit",
                    "city",
                    "active",
                    "夜班电车临时改道",
                    "施工让末班车绕开旧城区。",
                    ("alma", "sei"),
                )
            )
            graph = service.prepare_daily_story_skeleton(1)
            topics = [
                node.topic
                for node in graph.nodes
                if node.kind is StoryNodeKind.ARRIVAL_ORDER
            ]
            self.assertTrue(topics)
            self.assertTrue(any("夜班电车临时改道" in topic for topic in topics))

    def test_dialogue_transcript_receipt_is_idempotent_without_ack_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, advance_minutes=0)
            lines = [{"line_id": "line_1", "speaker_id": "alma", "text": "听说电车改道了。"}]
            with WorldStore(path) as store, store.transaction():
                service._persist_dialogue_transcript(
                    store, story_day=1, scene_id="day_1_customer_1_order", lines=lines
                )
                service._persist_dialogue_transcript(
                    store, story_day=1, scene_id="day_1_customer_1_order", lines=lines
                )
                records = [
                    event
                    for event in store.list_events()
                    if event["event_type"] == "dialogue_transcript"
                ]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["payload"]["lines"], lines)

    def test_day_one_narrative_perspectives_are_personal_and_actionable(self) -> None:
        names = {"alma": "Alma", "stella": "Stella", "dorothy": "Dorothy"}
        events = [
            item.to_dict() | {"event_id": index}
            for index, item in enumerate(CODE_OWNED_DAY_ONE_EVENTS, start=1)
        ]
        perspectives = [
            narrative.perspective_for_event(event, names, 0)
            for event in events
        ]
        topics = [item.event_topic for item in perspectives]
        self.assertEqual(len(set(topics)), 3)
        for topic, perspective in zip(topics, perspectives):
            self.assertTrue(perspective.anchor in topic)
            self.assertRegex(perspective.unresolved_question, r"还是|或")
            for stock in ("外面都在谈", "气象台", "预计", "街区商户", "施工封闭"):
                self.assertNotIn(stock, topic)

    def test_fallback_arrival_uses_customer_perspective(self) -> None:
        event = CODE_OWNED_DAY_ONE_EVENTS[0].to_dict() | {"event_id": 1}
        scene = scene_dialogue.fallback_scene(
            event, {"alma": "Alma", "stella": "Stella"}, 0
        )
        self.assertIn("路线", scene.lines[0].text)
        self.assertNotIn("外面都在谈", scene.lines[0].text)

    def test_event_premise_does_not_leak_unknown_internal_event_type(self) -> None:
        premise = narrative.event_premise(
            {
                "event_id": 99,
                "event_type": "story_arc_started",
                "actor_id": "alma",
                "target_id": "dana",
                "payload": {"arc_id": "arc_alma_dana", "goal_id": "goal_42"},
            },
            {"alma": "Alma", "dana": "Dana"},
            480,
        )
        self.assertNotIn("story_arc_started", premise)
        self.assertNotIn("arc_alma_dana", premise)
        self.assertNotIn("goal_42", premise)
        self.assertIn("Alma", premise)
        self.assertIn("Dana", premise)

    def test_day_one_sources_are_materialized_public_events_not_story_arcs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            with WorldStore(db_path) as store:
                create_demo_world(store, MockProvider(), seed=7)
                # Bootstrap creates only internal story arcs. The skeleton
                # preparation must materialize the three public Day 1 events.
            graph = WorldSceneService(
                db_path, provider_factory=MockProvider, advance_minutes=0
            ).prepare_daily_story_skeleton(1)
            self.assertEqual(len(graph.source_event_ids), 3)
            with WorldStore(db_path) as store:
                selected = [
                    next(event for event in store.list_events() if event["event_id"] == event_id)
                    for event_id in graph.source_event_ids
                ]
                self.assertTrue(all(event["event_type"] == "character_story_stage" for event in selected))
                self.assertFalse(any("story_arc_started" in repr(event) for event in selected))

    def test_daily_source_events_use_explicit_narrative_allowlist(self) -> None:
        events = [
            {"event_id": 1, "event_type": "story_arc_started", "actor_id": "alma", "target_id": "dana", "payload": {}},
            {"event_id": 2, "event_type": "setup", "actor_id": "stella", "target_id": "sei", "payload": {}},
            {"event_id": 3, "event_type": "goal_created", "actor_id": "sei", "target_id": "stella", "payload": {}},
            {"event_id": 4, "event_type": "public_world_event", "actor_id": "alma", "target_id": "stella", "payload": {}},
            {"event_id": 5, "event_type": "worked", "actor_id": "dana", "target_id": "dorothy", "payload": {}},
        ]
        selected = WorldSceneService._daily_source_events(events)
        self.assertEqual([event["event_type"] for event in selected], ["worked", "public_world_event"])

    def test_story_day_parser_handles_all_scene_id_forms(self) -> None:
        for scene_id in (
            "day_1_customer_1_order",
            "pre_opening_day_1",
            "break_day_1",
            "music_selection_day_1",
            "opening_day_1",
        ):
            with self.subTest(scene_id=scene_id):
                self.assertEqual(WorldSceneService._story_day_for_scene(scene_id), 1)

    def test_generated_context_marks_first_and_second_half_of_vanilla_shift(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            provider = RecordingProvider()
            WorldSceneService(
                db_path,
                provider_factory=lambda: provider,
                advance_minutes=0,
            ).prepare_daily_story_graph(1)

            directions = [
                context.scene_direction
                for context in (*provider.dialogue_contexts, *provider.player_contexts)
                if context.scene_direction is not None
            ]
            self.assertTrue(any(item.shift_phase == "first_half" for item in directions))
            self.assertTrue(any(item.shift_phase == "second_half" for item in directions))
            first_half = [
                item for item in directions if item.shift_phase == "first_half"
            ]
            self.assertTrue(first_half)
            self.assertTrue(
                all(
                    item.music_policy == "continue_selected_shift_music"
                    for item in first_half
                )
            )
            second_half = [
                item for item in directions if item.shift_phase == "second_half"
            ]
            self.assertTrue(second_half)
            self.assertTrue(
                all(item.music_policy == "reuse_playlist_after_break" for item in second_half)
            )
            self.assertTrue(
                all(item.break_save == "resume_after_native_save" for item in second_half)
            )

    def test_local_fallback_keeps_a_concrete_callback_without_stock_closers(self) -> None:
        scene = scene_dialogue.fallback_scene(
            {
                "event_id": 1,
                "event_type": "worked",
                "actor_id": "dana",
                "target_id": "dorothy",
            },
            {"dana": "Dana", "dorothy": "Dorothy"},
            480,
        )
        text = "\n".join(line.text for line in scene.lines)
        for stock in (
            "我先找个位置坐",
            "吧台一直在这儿",
            "音乐不错",
            "刚才那件事",
            "话题不用跟着杯子",
            "下一轮再接着说",
            "刚才提到的安排",
            "还没说完",
            "先放到明天再想",
        ):
            self.assertNotIn(stock, text)
        self.assertEqual(len(scene.lines), 3)
        self.assertNotIn(scene.order.requested_name if scene.order else "", scene.lines[1].text)
        self.assertEqual(scene.lines[2].text, scene.order.display_text if scene.order else "")
        self.assertNotIn("听说", text)
        self.assertNotIn("今晚还真让人碰上了", text)

    def test_fallback_departures_vary_by_durable_event_identity(self) -> None:
        first = scene_dialogue.fallback_departure("alma", 21)
        repeat = scene_dialogue.fallback_departure("alma", 21)
        next_day = scene_dialogue.fallback_departure("alma", 22)
        self.assertEqual(first, repeat)
        self.assertNotEqual(first, next_day)
        self.assertNotEqual(first, scene_dialogue.fallback_departure("sei", 21))

        anchored = scene_dialogue.fallback_scene(
            {
                "event_id": 2,
                "event_type": "worked",
                "actor_id": "dana",
                "target_id": "dorothy",
            },
            {"dana": "Dana", "dorothy": "Dorothy"},
            480,
            event_topic="Dana刚结束工作并拿到120信用点，今晚想确认这笔钱该怎么用。",
        )
        self.assertIn("Dana刚结束工作并拿到120信用点", anchored.lines[0].text)
        self.assertNotIn(anchored.order.requested_name if anchored.order else "", anchored.lines[1].text)
        self.assertEqual(anchored.lines[2].text, anchored.order.display_text if anchored.order else "")
        self.assertLessEqual(len(anchored.lines[1].text), 72)
        reaction = scene_dialogue.fallback_reaction(
            DrinkOrder("order_1", "alma", "moonblast", "Moonblast", ("strong",), AlcoholRequirement.REQUIRED, "Jill，一杯 Moonblast。"),
            WorldSceneService._candidate_result(
                DrinkOrder("order_1", "alma", "moonblast", "Moonblast", ("strong",), AlcoholRequirement.REQUIRED, "Jill，一杯 Moonblast。"),
                ServiceCategory.EXACT,
            ),
            9,
            event_topic="市中心交通线路临时调整",
            unresolved_question="Alma是否会改变明早的路线",
        )
        reaction_text = "\n".join(line.text for line in reaction.lines)
        self.assertEqual(len(reaction.lines), 3)
        self.assertNotIn("你刚才说的", reaction_text)
        self.assertNotIn("先放到明天再想", reaction_text)
        self.assertNotIn("味道对了", reaction_text)
        self.assertIn("明早见客户的安排", reaction_text)
        self.assertNotIn("市中心交通线路临时调整", reaction_text)
        self.assertEqual(reaction.lines[-1].line_id, "departure")
        self.assertNotIn("回头再聊", reaction_text)
        self.assertLessEqual(max(len(line.text) for line in reaction.lines), 72)

    @staticmethod
    def _prepare(db_path: Path) -> DailyStoryGraph:
        return WorldSceneService(
            db_path,
            provider_factory=MockProvider,
            advance_minutes=0,
        ).prepare_daily_story_graph(1)

    @staticmethod
    def _ack(scene_id: str, request_id: str, outcome: str) -> dict[str, object]:
        return {
            "protocol_version": 1,
            "request_id": request_id,
            "client_session_id": "story-session-0001",
            "scene_id": scene_id,
            "outcome": outcome,
        }

    @staticmethod
    def _open(service: WorldSceneService, key: str) -> ScenePackage:
        return service.open_scene({
            "protocol_version": 1, "request_id": f"open-{key}", "client_session_id": "story-session-0001",
        })

    def _continue_scene(self, service: WorldSceneService, expected_id: str) -> ScenePackage:
        scene = self._open(service, expected_id)
        self.assertEqual(scene.scene_id, expected_id)
        self.assertIsNone(scene.order)
        service.ack_scene(self._ack(scene.scene_id, f"ack-{expected_id}", "continued_in_bar"))
        return scene

    def _start_shift(self, service: WorldSceneService, day: int = 1) -> None:
        self._continue_scene(service, f"opening_day_{day}")
        doorbell = self._continue_scene(service, f"doorbell_day_{day}")
        self.assertTrue(all(line.speaker_id is None for line in doorbell.lines))
        suffix = "_local" if service.experience_mode == "local" else ""
        self._continue_scene(service, f"pre_opening_day_{day}{suffix}")
        self._continue_scene(service, f"music_selection_day_{day}")

    def _start_order(self, service: WorldSceneService, key: str) -> ScenePackage:
        scene = self._open(service, key)
        self.assertIsNotNone(scene.order)
        service.ack_scene(self._ack(scene.scene_id, f"start-{key}", "order_started"))
        return scene

    def _order_request(self, scene: ScenePackage, key: str) -> dict[str, object]:
        assert scene.order is not None
        return {
            "protocol_version": 1, "request_id": f"serve-{key}", "client_session_id": "story-session-0001",
            "scene_id": scene.scene_id, "order_id": scene.order.order_id,
            "drink": self._exact_drink(scene.order.requested_drink_id),
        }

    @staticmethod
    def _exact_drink(drink_id: str) -> dict[str, object]:
        recipe = next(item for item in DRINK_RECIPES if item.drink_id == drink_id)
        ingredients = list(recipe.ingredients)
        if recipe.optional_karmotrine:
            ingredients[4] = 1
        return {
            "adelhyde": ingredients[0],
            "bronson_extract": ingredients[1],
            "powdered_delta": ingredients[2],
            "flanergide": ingredients[3],
            "karmotrine": ingredients[4],
            "ice": int(recipe.ice),
            "aged": int(recipe.aged),
            "preparation": recipe.preparation,
        }

    def test_graph_is_bounded_has_four_branches_and_strict_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            graph = self._prepare(Path(temp_dir) / "world.sqlite3")

        self.assertEqual(DailyStoryGraph.from_dict(graph.to_dict()), graph)
        arrivals = [
            node for node in graph.nodes if node.kind is StoryNodeKind.ARRIVAL_ORDER
        ]
        self.assertGreaterEqual(len(arrivals), 1)
        self.assertLessEqual(len(arrivals), MAX_DAILY_CUSTOMERS)
        self.assertEqual(len(graph.nodes), len(arrivals) * 6)
        for arrival in arrivals:
            self.assertEqual(
                set(dict(arrival.branch_targets)),
                {category.value for category in ServiceCategory},
            )

        malformed = copy.deepcopy(graph.to_dict())
        malformed["unexpected"] = True
        with self.assertRaises(ValueError):
            DailyStoryGraph.from_dict(malformed)

        duplicate_branch = copy.deepcopy(graph.to_dict())
        first_arrival = next(
            node
            for node in duplicate_branch["nodes"]
            if node["kind"] == StoryNodeKind.ARRIVAL_ORDER.value
        )
        first_arrival["branch_targets"]["exact"] = first_arrival[
            "branch_targets"
        ]["wrong"]
        with self.assertRaises(ValueError):
            DailyStoryGraph.from_dict(duplicate_branch)

        if len(arrivals) > 1:
            cyclic = copy.deepcopy(graph.to_dict())
            first_merge = next(
                node
                for node in cyclic["nodes"]
                if node["node_id"] == arrivals[0].branch_targets[0][1].replace(
                    "_exact", "_merge"
                )
            )
            first_merge["next_node_id"] = arrivals[0].node_id
            with self.assertRaisesRegex(ValueError, "cycle"):
                DailyStoryGraph.from_dict(cyclic)

    def test_stage19_opens_with_preparation_music_and_midshift_break(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            service.prepare_story_day({"request_id": "stage19-prepare"})

            self._continue_scene(service, "opening_day_1")
            self._continue_scene(service, "doorbell_day_1")
            pre_opening = self._continue_scene(service, "pre_opening_day_1")
            self.assertGreaterEqual(len(pre_opening.lines), 2)
            # Opening the native jukebox must not advance the game until READY.
            music = self._open(service, "music")
            self.assertEqual(music.scene_id, "music_selection_day_1")
            self.assertEqual(self._open(service, "music-again"), music)
            service.ack_scene(self._ack(music.scene_id, "ready", "continued_in_bar"))
            first = self._open(service, "first")
            self.assertIsNotNone(first.order)
            self.assertGreaterEqual(len(first.lines), 3)

    def test_stage19_ignores_stale_break_marker_before_customer_three(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            service.prepare_story_day({"request_id": "stage19-stale-prepare"})
            with WorldStore(db_path) as store:
                store.set_meta("break_pending_day_1", "1")

            scene = service.open_scene(
                {
                    "protocol_version": 1,
                    "request_id": "stage19-stale-open",
                    "client_session_id": "stage19-stale-session",
                }
            )
            self.assertNotEqual(scene.scene_id, "break_day_1")
            with WorldStore(db_path) as store:
                self.assertEqual(store.get_meta("break_pending_day_1"), "0")

    def test_pre_opening_avoids_stock_management_lines(self) -> None:
        pre_opening = WorldSceneService._daily_interlude_scene(1, "pre_opening")
        pre_opening_text = "".join(line.text for line in pre_opening.lines)
        self.assertNotIn("老板我自己", pre_opening_text)
        self.assertNotIn("先把吧台准备好，灯光我来处理", pre_opening_text)

    def test_ready_graph_replays_without_constructing_a_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            provider = RecordingProvider()
            graph = WorldSceneService(
                db_path,
                provider_factory=lambda: provider,
                advance_minutes=0,
            ).prepare_daily_story_graph(1)
            self.assertGreater(provider.dialogue_calls, 0)
            self.assertGreater(provider.player_calls, 0)

            def forbidden_factory():
                raise AssertionError("ready replay constructed a provider")

            replay = WorldSceneService(
                db_path,
                provider_factory=forbidden_factory,
                advance_minutes=0,
            ).prepare_daily_story_graph(1)
            self.assertEqual(replay, graph)

    def test_local_experience_builds_taste_only_graph_without_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"

            def forbidden_factory():
                raise AssertionError("local experience constructed a provider")

            graph = WorldSceneService(
                db_path,
                provider_factory=forbidden_factory,
                experience_mode="local",
                advance_minutes=0,
            ).prepare_daily_story_graph(1)
            self.assertTrue(graph.generation_version.endswith("_local"))
            arrival = next(
                node for node in graph.nodes if node.kind is StoryNodeKind.ARRIVAL_ORDER
            )
            assert arrival.scene is not None and arrival.scene.order is not None
            self.assertIn("来杯", arrival.scene.order.display_text)
            self.assertNotIn("事件", "".join(line.text for line in arrival.scene.lines))

    def test_local_menu_varies_across_days_and_replays_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, experience_mode="local")
            customers = []
            flavors = set()
            for day in range(1, 13):
                graph = service.prepare_daily_story_skeleton(day)
                orders = [n.scene.order for n in graph.nodes if n.scene and n.scene.order]
                tastes = {order.preference_tags[0] for order in orders}
                self.assertEqual(len(tastes), 3)
                flavors.update(tastes)
                customers.append(tuple(order.customer_id for order in orders))
                for order in orders:
                    self.assertEqual(len(order.preference_tags), 1)
                    self.assertIn("酒精", order.display_text)
                    taste = {"sweet": "甜的", "sour": "酸的", "spicy": "辣的",
                             "bitter": "苦的", "bubbly": "带气泡的"}[order.preference_tags[0]]
                    self.assertIn(taste, order.display_text)
                self.assertEqual(service.prepare_daily_story_skeleton(day), graph)
            self.assertEqual(len(set(customers[4:8])), 4)
            self.assertEqual(flavors, {"sweet", "sour", "spicy", "bitter", "bubbly"})

    def test_local_order_explains_missing_alcohol_and_replays_actual_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            service.prepare_story_day({})
            self._start_shift(service)
            arrival = service.open_scene({"request_id": "arrival"})
            self.assertEqual(len(arrival.lines), 2)
            self.assertTrue(arrival.lines[0].text.endswith(arrival.order.display_text))
            self.assertLess(len(arrival.order.display_text), len(arrival.lines[0].text))
            service.ack_scene(self._ack(arrival.scene_id, "ordered", "order_started"))
            drink = self._exact_drink("srush")
            drink["karmotrine"] = 0
            result = service.resolve_order({
                "request_id": "dry", "scene_id": arrival.scene_id,
                "order_id": arrival.order.order_id, "drink": drink,
            })
            self.assertEqual(result.income_delta, 0)
            self.assertIn("没加酒精", result.scene.lines[0].text)
            resumed = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            self.assertEqual(resumed.open_scene({"request_id": "resume"}), result.scene)

    def test_local_experience_resolves_drink_without_provider_dialogue(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"

            def forbidden_factory():
                raise AssertionError("local experience constructed a provider")

            service = WorldSceneService(
                db_path,
                provider_factory=forbidden_factory,
                experience_mode="local",
                daily_story_mode=True,
                advance_minutes=0,
            )
            service.prepare_story_day({"request_id": "local-prepare"})
            self._start_shift(service)
            arrival = self._start_order(service, "local")
            result = service.resolve_order(self._order_request(arrival, "local"))
            self.assertEqual(result.scene.lines[-1].line_id, "departure")
            self.assertNotIn("安排", "".join(line.text for line in result.scene.lines))

    def _serve_customer(
        self, service: WorldSceneService, key: str, *, wrong: bool = False,
    ) -> tuple[DrinkOrder, OrderResolution]:
        scene = self._start_order(service, key)
        request = self._order_request(scene, key)
        if wrong:
            request["drink"] = {
                "adelhyde": 1, "bronson_extract": 0, "powdered_delta": 0, "flanergide": 0,
                "karmotrine": 0, "ice": 0, "aged": 0, "preparation": "mixed",
            }
        result = service.resolve_order(request)
        service.ack_scene(self._ack(result.scene.scene_id, f"leave-{key}", "continued_in_bar"))
        return scene.order, result

    def test_shift_keeps_unspoken_memories_out_of_jills_turns(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            provider = RecordingProvider()
            service = WorldSceneService(path, daily_story_mode=True, provider_factory=lambda: provider)
            graph = service.prepare_daily_story_skeleton(1)
            customer = graph.node(graph.entry_node_id).customer_id
            self._start_shift(service)
            provider.dialogue_contexts.clear()
            provider.player_contexts.clear()
            marker = "Q9Z"
            with WorldStore(path) as store:
                source = store.append_event(store.current_tick, "private_fact", customer)
                store.append_memory(customer, source, 1.0, marker, ["va11_hall_a", "unresolved"])

            self._serve_customer(service, "private")
            for reaction in (False, True):
                with self.subTest(reaction=reaction):
                    speakers = [c for c in provider.dialogue_contexts if (c.service_result is not None) == reaction]
                    players = [c for c in provider.player_contexts if (c.service_result is not None) == reaction]
                    self.assertTrue(speakers and players)
                    for context in speakers:
                        memories = dialogue_observation(context)["private_relevant_memories"]
                        self.assertIn(marker, [item["summary"] for item in memories])
                    for context in players:
                        # Check the complete outgoing observation, including premise and direction.
                        observation = player_dialogue_observation(context)
                        self.assertFalse(marker in json.dumps(observation), "Jill received an unspoken private memory")
                        self.assertNotIn("角色记得", context.premise)

    def test_prefetch_leaves_dialogue_until_the_actual_half_of_the_shift(self) -> None:
        event_days = []

        class EventProvider(RecordingProvider):
            def generate_world_event_candidates(self, day, context):
                event_days.append(day)
                return (PublicWorldEvent(
                    "prefetched_transit", "city", "developing", "夜班电车改道",
                    "旧城区的施工让末班车绕行。", ("alma", "stella"),
                ),)

        with tempfile.TemporaryDirectory() as root:
            provider = EventProvider()
            service = WorldSceneService(
                Path(root) / "world.sqlite3", daily_story_mode=True, prefetch_days=1,
                provider_factory=lambda: provider,
            )
            service.prepare_story_day({})
            service.wait_for_background_generation(5)
            self.assertEqual(event_days, [2])
            self.assertEqual((provider.dialogue_calls, provider.player_calls), (0, 0))
            with WorldStore(service.db_path) as store:
                self.assertEqual(store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)["status"], "ready")
            self._start_shift(service)
            for number in range(1, 4):
                if number == 3:
                    pause = service.open_scene({"request_id": "pause"})
                    self.assertEqual(pause.scene_id, "break_day_1")
                    service.ack_scene(self._ack(pause.scene_id, "resume", "continued_in_bar"))
                provider.dialogue_contexts.clear()
                provider.player_contexts.clear()
                self._serve_customer(service, str(number))
                for contexts in (provider.dialogue_contexts, provider.player_contexts):
                    self.assertTrue(contexts)
                    for context in contexts:
                        direction = context.scene_direction
                        self.assertEqual(direction.shift_phase, "first_half" if number < 3 else "second_half")
                        if number == 3:
                            self.assertEqual(direction.music_policy, "reuse_playlist_after_break")
                            self.assertEqual(direction.break_save, "resume_after_native_save")

    def test_break_save_restores_first_two_drinks_and_allows_a_different_final_drink(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            saves = PairedSaveManager(path, Path(root) / "native", Path(root) / "paired")
            native = saves.native_save_path(1)
            native.parent.mkdir()
            native.write_text("break", encoding="utf-8")

            def resume():
                service = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
                self.assertEqual(service.prepare_story_day({})["world_day"], 1)
                return service

            service = resume()
            self._start_shift(service)
            income = sum(self._serve_customer(service, str(i))[1].income_delta for i in (1, 2))
            self.assertGreater(income, 0)
            for attempt in ("first", "restored"):
                pause = service.open_scene({"request_id": f"pause-{attempt}"})
                self.assertEqual(pause.scene_id, "break_day_1")
                if attempt == "first":
                    # GameMaker saves before acknowledging the break.
                    saves.save_slot(1)
                service.ack_scene(self._ack(pause.scene_id, f"resume-{attempt}", "continued_in_bar"))
                order, result = self._serve_customer(service, attempt, wrong=attempt == "first")
                if attempt == "first":
                    first_order = order
                    self.assertEqual(result.result.category, ServiceCategory.WRONG)
                    self.assertEqual(result.income_delta, 0)
                else:
                    self.assertEqual(order, first_order)
                    self.assertGreater(result.income_delta, 0)
                for stage in ("closing", "settlement"):
                    scene = service.open_scene({"request_id": f"{stage}-{attempt}"})
                    self.assertEqual(scene.scene_id, f"{stage}_day_1")
                    service.ack_scene(self._ack(scene.scene_id, f"ack-{stage}-{attempt}", "continued_in_bar"))
                with WorldStore(path) as store:
                    self.assertEqual(store.event_counts()["drink_served"], 3)
                    self.assertEqual(store.event_counts()["player_shift_completed"], 1)
                    self.assertEqual(int(store.get_meta("player_shift_income_day_1")), income + result.income_delta)
                # Visiting again must reflect the outcome in this save, even when the
                # alternate timeline has already generated and displayed its order.
                self._start_shift(service, day=2)
                self._serve_customer(service, "day-two-first")
                returning = self._open(service, "day-two-return")
                self.assertEqual(returning.order.customer_id, order.customer_id)
                self.assertEqual(returning.order.requested_drink_id == order.requested_drink_id, attempt == "first")
                self.assertEqual("上次没喝成" in returning.lines[0].text, attempt == "first")
                if attempt == "first":
                    saves.restore_slot(1)
                    service = resume()
                    with WorldStore(path) as store:
                        self.assertEqual(int(store.get_meta("player_shift_income")), income)
                        self.assertEqual(store.event_counts()["drink_served"], 2)

    def test_return_order_uses_settled_drinks_even_if_tomorrow_is_prefetched(self) -> None:
        for mode in ("local", "agent"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "world.sqlite3"

                def reopen():
                    return WorldSceneService(
                        path, daily_story_mode=True, experience_mode=mode,
                        provider_factory=RecordingProvider, prefetch_days=1,
                    )

                service = reopen()
                service.prepare_story_day({})
                service.wait_for_background_generation(5)
                self._start_shift(service)
                self._serve_customer(service, "first")
                missed, result = self._serve_customer(service, "second", wrong=True)
                self.assertEqual(result.result.category, ServiceCategory.WRONG)
                self._continue_scene(service, "break_day_1")
                self._serve_customer(service, "third")
                self._continue_scene(service, "closing_day_1")
                self._continue_scene(service, "settlement_day_1")

                service = reopen()
                self.assertEqual(service.prepare_story_day({})["world_day"], 2)
                service.wait_for_background_generation(5)
                self._start_shift(service, day=2)
                retry = self._open(service, "retry")
                self.assertEqual(retry.order.customer_id, missed.customer_id)
                self.assertEqual(retry.order.requested_drink_id, missed.requested_drink_id)
                self.assertNotEqual(retry.order.order_id, missed.order_id)
                self.assertIn("上次", "".join(line.text for line in retry.lines))
                self.assertEqual(self._open(reopen(), "reopened"), retry)
                service.ack_scene(self._ack(retry.scene_id, "start-retry", "order_started"))
                request = self._order_request(retry, "retry")
                served = service.resolve_order(request)
                self.assertEqual(served.result.category, ServiceCategory.EXACT)
                self.assertEqual(reopen().resolve_order(request), served)
                with WorldStore(path) as store:
                    self.assertEqual(store.event_counts()["drink_served"], 4)
                    self.assertEqual(int(store.get_meta("player_shift_income")), served.income_delta)

    def test_late_reaction_keeps_the_acknowledged_fallback_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, provider_factory=RecordingProvider)
            retry = WorldSceneService(path, daily_story_mode=True, provider_factory=RecordingProvider)
            service.prepare_story_day({})
            self._start_shift(service)
            arrival = service.open_scene({"request_id": "arrival"})
            service.ack_scene(self._ack(arrival.scene_id, "ack", "order_started"))
            request = {
                "request_id": "serve", "scene_id": arrival.scene_id, "order_id": arrival.order.order_id,
                "drink": self._exact_drink(arrival.order.requested_drink_id),
            }
            reaction = service._dialogue.reaction
            seen = []
            generated = []

            def delayed_reaction(*args, **kwargs):
                result = retry.resolve_order(dict(request, request_id="retry"))
                seen.append(result)
                retry.ack_scene(self._ack(result.scene.scene_id, "shown", "continued_in_bar"))
                generated.append(reaction(*args, **kwargs))
                return generated[0]

            with patch.object(scene_dialogue.SceneDialogue, "reaction", side_effect=delayed_reaction):
                response = service.resolve_order(request)
            self.assertNotEqual(generated[0], response.scene)
            self.assertEqual(seen, [response])
            self.assertEqual(retry.resolve_order(request), response)
            with WorldStore(path) as store:
                self.assertEqual(store.event_counts()["drink_served"], 1)
                self.assertEqual(int(store.get_meta("player_shift_income")), response.income_delta)

    def test_on_demand_mode_generates_only_reached_scene_and_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            provider = RecordingProvider()
            service = WorldSceneService(
                db_path,
                provider_factory=lambda: provider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            service.prepare_story_day({"request_id": "on-demand-prepare"})
            self.assertEqual((provider.dialogue_calls, provider.player_calls), (0, 0))

            self._start_shift(service)
            self.assertEqual((provider.dialogue_calls, provider.player_calls), (2, 2))

            arrival = self._start_order(service, "on-demand")
            self.assertEqual((provider.dialogue_calls, provider.player_calls), (4, 5))
            service.resolve_order(self._order_request(arrival, "on-demand"))
            self.assertEqual((provider.dialogue_calls, provider.player_calls), (6, 6))
            reaction_direction = provider.dialogue_contexts[-1].scene_direction
            assert reaction_direction is not None
            self.assertNotIn("刚才提到的安排", reaction_direction.unresolved_question)
            self.assertIn("接下来会怎样", reaction_direction.unresolved_question)

    def test_failed_generation_reuses_sources_and_records_only_safe_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"

            def failing_factory():
                raise RuntimeError("secret provider detail")

            with self.assertRaises(RuntimeError):
                WorldSceneService(
                    db_path,
                    provider_factory=failing_factory,
                    advance_minutes=0,
                ).prepare_daily_story_graph(1)
            with WorldStore(db_path) as store:
                failed = store.get_daily_story_graph(
                    1, DAILY_STORY_GRAPH_VERSION
                )
                self.assertIsNotNone(failed)
                assert failed is not None
                source_ids = failed["source_event_ids"]
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error_code"], "RuntimeError")
                self.assertNotIn("secret", repr(failed))
                self.assertEqual(failed["attempt_count"], 1)

            graph = self._prepare(db_path)
            self.assertEqual(graph.source_event_ids, source_ids)
            with WorldStore(db_path) as store:
                ready = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(ready)
                assert ready is not None
                self.assertEqual(ready["status"], "ready")
                self.assertEqual(ready["attempt_count"], 2)
                self.assertIsNone(ready["error_code"])

    def test_byok_failure_falls_back_to_a_playable_local_graph(self) -> None:
        class FailingBYOKProvider:
            @staticmethod
            def decide(context):
                return MockProvider().decide(context)

            @staticmethod
            def generate_dialogue_line(context):
                raise BYOKTransportError("private transport detail")

            @staticmethod
            def generate_player_dialogue_line(context):
                raise BYOKTransportError("private transport detail")

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            graph = WorldSceneService(
                db_path,
                provider_factory=FailingBYOKProvider,
                advance_minutes=0,
                daily_story_mode=True,
            ).prepare_daily_story_graph(1)
            self.assertEqual(graph.day_index, 1)
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record["status"], "ready")
                self.assertIsNone(record["error_code"])

    def test_required_provider_failure_does_not_use_local_dialogue(self) -> None:
        class FailingBYOKProvider:
            @staticmethod
            def decide(context):
                return MockProvider().decide(context)

            @staticmethod
            def generate_dialogue_line(context):
                raise BYOKTransportError("private transport detail")

            @staticmethod
            def generate_player_dialogue_line(context):
                raise BYOKTransportError("private transport detail")

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=FailingBYOKProvider,
                advance_minutes=0,
                daily_story_mode=True,
                allow_provider_fallback=False,
            )
            with self.assertRaises(BYOKTransportError):
                service.prepare_daily_story_graph(1)
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["error_code"], "BYOKTransportError")

    def test_interrupted_generation_is_retried_with_the_same_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            with WorldStore(db_path) as store:
                create_demo_world(store, MockProvider(), seed=7)
                WorldSceneService._ensure_day_one_public_events(store, 1)
                events = WorldSceneService._daily_source_events(store.list_events())
                source_ids = tuple(event["event_id"] for event in events)
                store.begin_daily_story_graph(
                    1,
                    DAILY_STORY_GRAPH_VERSION,
                    store.current_tick,
                    source_ids,
                )

            graph = self._prepare(db_path)
            self.assertEqual(graph.source_event_ids, source_ids)
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record["status"], "ready")
                self.assertEqual(record["attempt_count"], 2)

    def test_late_dialogue_cannot_replace_a_playable_graph_or_its_cursor(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class SlowDialogue(RecordingProvider):
            def generate_dialogue_line(self, context):
                started.set()
                release.wait(5)
                return super().generate_dialogue_line(context)

        with tempfile.TemporaryDirectory() as temp_dir, ThreadPoolExecutor(2) as pool:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, provider_factory=SlowDialogue)
            pending = pool.submit(service.prepare_daily_story_graph, 1)
            try:
                self.assertTrue(started.wait(2))
                graph = pool.submit(service.prepare_daily_story_skeleton, 1).result(timeout=2)
                next_node = "day_1_customer_1_exact"
                with WorldStore(path) as store:
                    store.advance_daily_story_cursor(
                        1, graph.generation_version, graph.entry_node_id, next_node
                    )
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5), graph)
            with WorldStore(path) as store:
                progress = store.get_daily_story_progress(1, graph.generation_version)
                self.assertEqual(progress["current_node_id"], next_node)

    def test_concurrent_order_retries_charge_once_and_reject_changed_input(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            def session():
                return WorldSceneService(path, daily_story_mode=True, experience_mode="local")

            service = session()
            service.prepare_story_day({})
            self._start_shift(service)
            scene = service.open_scene({"request_id": "arrival"})
            service.ack_scene(self._ack(scene.scene_id, "ack", "order_started"))
            request = {
                "scene_id": scene.scene_id, "order_id": scene.order.order_id,
                "drink": self._exact_drink(scene.order.requested_drink_id),
            }
            barrier = threading.Barrier(4)

            def serve(index):
                worker = session()
                barrier.wait(timeout=5)
                return worker.resolve_order(dict(request, request_id=f"retry-{index}"))

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(serve, range(4)))
            self.assertTrue(all(result == results[0] for result in results))
            self.assertGreater(results[0].income_delta, 0)
            conflict = dict(request, drink=dict(request["drink"], karmotrine=0))
            for key, code in (("retry-0", "request_id_conflict"), ("new", "order_already_resolved")):
                with self.assertRaises(BridgeError) as error:
                    service.resolve_order(dict(conflict, request_id=key))
                self.assertEqual(error.exception.code, code)
            with WorldStore(path) as store:
                self.assertEqual(len(store.list_story_branch_commits()), 1)
                self.assertEqual(int(store.get_meta("player_shift_income")), results[0].income_delta)
                self.assertEqual(sum(e["event_type"] == "drink_served" for e in store.list_events()), 1)
                self.assertIsNone(store.get_meta("bridge_order_request:new"))

    def test_standalone_interrupt_and_legacy_receipts_never_repeat_service(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, advance_minutes=60)
            scene = service.open_scene({"request_id": "arrival"})
            service.ack_scene(self._ack(scene.scene_id, "ack", "order_started"))
            request = {
                "request_id": "serve", "scene_id": scene.scene_id,
                "order_id": scene.order.order_id,
                "drink": self._exact_drink(scene.order.requested_drink_id),
            }
            with patch.object(scene_dialogue.SceneDialogue, "reaction", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    service.resolve_order(request)
            replay = WorldSceneService(path).resolve_order(request)
            self.assertEqual(replay.income_delta, 0)
            key = f"bridge_order:{scene.order.order_id}"
            with WorldStore(path) as store:
                record = json.loads(store.get_meta(key))
                self.assertEqual(record["scene"], replay.scene.to_dict())
                record["scene"] = None  # An interrupted save from before the atomic receipt.
                store.set_meta(key, json.dumps(record))
            recovered = service.resolve_order(request)
            self.assertEqual(recovered, replay)
            with WorldStore(path) as store:
                self.assertEqual(sum(e["event_type"] == "drink_served" for e in store.list_events()), 1)
                self.assertEqual(store.list_story_branch_commits(), [])
                self.assertIsNotNone(json.loads(store.get_meta(key))["scene"])

    def test_local_legacy_scene_ignores_remote_factory(self) -> None:
        def forbidden_factory():
            raise AssertionError("local legacy scene constructed a provider")

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3", experience_mode="local",
                provider_factory=forbidden_factory, advance_minutes=60,
            )
            scene = service.open_scene({"request_id": "local-legacy"})
            self.assertIsNotNone(scene.order)

    def test_migration_matches_exact_day_and_clears_transcript_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True)
            service.prepare_daily_story_skeleton(1)
            with WorldStore(path) as store:
                preserved = {
                    "bridge_ack:opening_day_10": "100",
                    "bridge_open:later": '{"story_day":10}',
                    "bridge_ack_request:later": '{"scene_id":"pre_opening_day_10"}',
                    "story_scene_node:later": '{"day_index":11}',
                    "bridge_open:unrelated": '{"scene":{"lines":[{"text":"opening_day_1"}]}}',
                }
                for key, value in preserved.items():
                    store.set_meta(key, value)
                store.set_meta("bridge_open:current", json.dumps({"story_day": 1}))
                store.set_meta("bridge_ack_request:current", '{"scene_id":"opening_day_1"}')
                store.set_meta("story_materialized_scene:v_local:pre_opening_day_1", "{}")
                for day in (1, 10):
                    service._persist_dialogue_transcript(
                        store, story_day=day, scene_id=f"opening_day_{day}", lines=[]
                    )
                with store.transaction():
                    store.migrate_incompatible_daily_story(1, "new_version")
                for key, value in preserved.items():
                    self.assertEqual(store.get_meta(key), value, key)
                self.assertIsNone(store.get_meta("bridge_open:current"))
                self.assertIsNone(store.get_meta("bridge_ack_request:current"))
                self.assertIsNone(store.get_meta("story_materialized_scene:v_local:pre_opening_day_1"))
                self.assertIsNone(store.get_meta("dialogue_transcript:opening_day_1"))
                service._persist_dialogue_transcript(
                    store, story_day=1, scene_id="opening_day_1", lines=[]
                )
                self.assertCountEqual(
                    [e["payload"]["story_day"] for e in store.list_events()
                     if e["event_type"] == "dialogue_transcript"],
                    [1, 10],
                )

    def test_future_graph_migration_preserves_active_shift(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            with WorldStore(path) as store:
                create_demo_world(store, MockProvider())
                event_id = store.append_event(0, "worked", "alma")
                store.begin_daily_story_graph(2, "old_version", 0, (event_id,))
                store.set_meta("current_story_day", 1)
                store.set_meta("player_shift_income", 180)
                store.set_meta("shift_phase", "save_required")
            WorldSceneService(path, experience_mode="local").prepare_daily_story_skeleton(2)
            with WorldStore(path) as store:
                self.assertEqual(store.get_meta("player_shift_income"), "180")
                self.assertEqual(store.get_meta("shift_phase"), "save_required")

    def test_switching_modes_keeps_served_drinks_and_active_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            local = WorldSceneService(path, experience_mode="local", daily_story_mode=True)
            local.prepare_story_day({})
            self._start_shift(local)
            arrival = local.open_scene({"request_id": "first-order"})
            assert arrival.order is not None
            local.ack_scene(self._ack(arrival.scene_id, "first-ack", "order_started"))
            result = local.resolve_order({
                "request_id": "serve", "scene_id": arrival.scene_id,
                "order_id": arrival.order.order_id,
                "drink": self._exact_drink(arrival.order.requested_drink_id),
            })
            with WorldStore(path) as store:
                income = store.get_meta("player_shift_income")
                self.assertGreater(int(income), 0)
                before = store.list_events()
            agent = WorldSceneService(path, experience_mode="agent", daily_story_mode=True)
            agent.prepare_story_day({})
            with WorldStore(path) as store:
                self.assertEqual(store.get_meta("player_shift_income"), income)
                self.assertEqual(store.list_events(), before)
                self.assertEqual(len(store.list_story_branch_commits()), 1)
            reaction = agent.open_scene({"request_id": "agent-reaction"})
            self.assertEqual(reaction.scene_id, result.scene.scene_id)
            self.assertNotEqual(reaction.lines, result.scene.lines)
            agent.ack_scene(self._ack(reaction.scene_id, "result-ack", "continued_in_bar"))
            local.prepare_story_day({})
            second = local.open_scene({"request_id": "second-order"})
            self.assertEqual(second.scene_id, "day_1_customer_2_order")
            self.assertTrue(second.order.order_id.endswith("_local"))
            with WorldStore(path) as store:
                self.assertEqual(store.get_meta("player_shift_income"), income)
                self.assertEqual(len(store.list_story_branch_commits()), 1)
                self.assertEqual(store._conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_mode_switch_recovers_completed_day_once(self) -> None:
        for previous, current in (("local", "agent"), ("agent", "local")):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "world.sqlite3"
                graph = WorldSceneService(path, experience_mode=previous).prepare_daily_story_skeleton(1)
                with WorldStore(path) as store:
                    store.advance_daily_story_cursor(1, graph.generation_version, graph.entry_node_id, None)
                    store.set_meta("player_shift_income", 180)
                service = WorldSceneService(path, experience_mode=current, daily_story_mode=True)
                for attempt in range(2):
                    result = service.prepare_story_day({"request_id": str(attempt)})
                    self.assertEqual(result["world_day"], 2)
                with WorldStore(path) as store:
                    self.assertEqual(store.get_meta("player_shift_income_day_1"), "180")
                    self.assertEqual(store.get_meta("player_shift_income"), "0")
                    self.assertEqual(sum(e["event_type"] == "player_shift_completed"
                                         for e in store.list_events()), 1)

    def test_stage21_migrates_old_active_day_back_to_opening(self) -> None:
        old_version = "stage_19_full_day_v1"
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            with WorldStore(db_path) as store:
                create_demo_world(store, MockProvider(), seed=7)
                WorldSceneService._ensure_day_one_public_events(store, 1)
                events = WorldSceneService._daily_source_events(store.list_events())
                source_ids = tuple(int(event["event_id"]) for event in events)
                store.begin_daily_story_graph(1, old_version, store.current_tick, source_ids)
                old_graph = service._build_daily_story_graph(
                    store, 1,
                    store.current_tick,
                    events,
                    {agent.agent_id: agent.display_name for agent in store.list_agents()},
                )
                old_graph = old_graph.to_dict()
                old_graph["generation_version"] = old_version
                store.complete_daily_story_graph(1, old_version, old_graph)
                store.advance_daily_story_cursor(
                    1, old_version, "day_1_customer_1_arrival", "day_1_customer_1_exact"
                )
                store.set_meta("bridge_ack:opening_day_1", "1")
                store.set_meta("bridge_ack:doorbell_day_1", "2")
                store.set_meta("bridge_ack:pre_opening_day_1", "3")
                store.set_meta("bridge_ack:music_selection_day_1", "4")
                store.set_meta("player_shift_income", "250")

            prepared = service.prepare_story_day(
                {"request_id": "stage21-migration", "client_session_id": "migration-session"}
            )
            self.assertEqual(prepared["world_day"], 1)
            with WorldStore(db_path) as store:
                self.assertIsNone(store.get_daily_story_graph(1, old_version))
                current = store.get_daily_story_progress(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(current)
                assert current is not None
                self.assertEqual(current["current_node_id"], "day_1_customer_1_arrival")
                self.assertIsNone(store.get_meta("bridge_ack:opening_day_1"))
                self.assertEqual(store.get_meta("player_shift_income"), "0")

    def test_stage21_migration_clears_all_current_day_receipts_but_preserves_history(self) -> None:
        old_version = "stage_19_full_day_v1"
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            with WorldStore(db_path) as store:
                create_demo_world(store, MockProvider(), seed=7)
                WorldSceneService._ensure_day_one_public_events(store, 1)
                events = WorldSceneService._daily_source_events(store.list_events())
                source_ids = tuple(int(event["event_id"]) for event in events)
                names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
                prior_graph = service._build_daily_story_graph(store, 1, 0, events, names).to_dict()
                prior_graph["generation_version"] = old_version
                store.begin_daily_story_graph(1, old_version, 0, source_ids)
                store.complete_daily_story_graph(1, old_version, prior_graph)
                store.advance_daily_story_cursor(
                    1, old_version, "day_1_customer_1_arrival", "day_1_customer_1_exact"
                )
                with store.transaction():
                    store._conn.execute(
                        "UPDATE daily_story_progress SET status = 'completed', current_node_id = NULL "
                        "WHERE day_index = 1 AND generation_version = ?",
                        (old_version,),
                    )

                active_graph = service._build_daily_story_graph(store, 2, 0, events, names).to_dict()
                active_graph["generation_version"] = old_version
                store.begin_daily_story_graph(2, old_version, 0, source_ids)
                store.complete_daily_story_graph(2, old_version, active_graph)
                store.advance_daily_story_cursor(
                    2, old_version, "day_2_customer_1_arrival", "day_2_customer_1_exact"
                )
                # A target-version draft may already exist when an interrupted
                # upgrade is retried; migration must remove it with the old one.
                target_graph = service._build_daily_story_graph(store, 2, 0, events, names).to_dict()
                store.begin_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION, 0, source_ids)
                store.complete_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION, target_graph)

                service_event_id = store.append_event(
                    0,
                    "drink_served",
                    "stella",
                    payload={"story_day": 2, "scene_id": "day_2_customer_3_order"},
                )
                current_transcript = store.append_event(
                    0,
                    "dialogue_transcript",
                    None,
                    payload={
                        "story_day": 2,
                        "scene_id": "day_2_customer_3_order",
                        "lines": [{"line_id": "dialogue_1", "speaker_id": "stella", "text": "交通线路改了。"}],
                    },
                )
                store.record_story_branch_commit(
                    day_index=2,
                    generation_version=old_version,
                    order_id="order_day_2_3",
                    arrival_node_id="day_2_customer_3_arrival",
                    result_node_id="day_2_customer_3_exact",
                    category="exact",
                    service_event_id=service_event_id,
                    income_delta=180,
                )
                for key, value in {
                    "bridge_ack:opening_day_2": "1",
                    "bridge_ack:pre_opening_day_2": "1",
                    "bridge_ack:music_selection_day_2": "1",
                    "bridge_ack:break_day_2": "1",
                    "bridge_scene:day_2_customer_3_order": "2",
                    "bridge_scene_payload:day_2_customer_3_order": json.dumps({"story_day": 2}),
                    "bridge_open:old-request": json.dumps({"story_day": 2}),
                    "bridge_order:order_day_2_3": json.dumps({"story_day": 2}),
                    "bridge_order_request:order_day_2_3": json.dumps({"story_day": 2}),
                    "story_scene_node:day_2_customer_3_order": json.dumps({"day_index": 2}),
                    "story_materialized_scene:day_2_customer_3_order": json.dumps({"story_day": 2}),
                    "break_pending_day_2": "1",
                    "music_selected_day_2": "1",
                }.items():
                    store.set_meta(key, value)
                store.set_meta("current_story_day", "2")
                store.set_meta("player_shift_income", "180")
                historical_relationship = store.get_relationship("dana", "dorothy")
                historical_event = store.append_event(0, "long_term_marker", "dana", "dorothy")
                historical_transcript = store.append_event(
                    0,
                    "dialogue_transcript",
                    None,
                    payload={"story_day": 1, "scene_id": "day_1_customer_1_order", "lines": []},
                )

            prepared = service.prepare_story_day(
                {"request_id": "stage21-history-migration", "client_session_id": "migration-session"}
            )
            self.assertEqual(prepared["world_day"], 2)
            with WorldStore(db_path) as store:
                self.assertIsNone(store.get_daily_story_graph(2, old_version))
                target = store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(target)
                assert target is not None
                self.assertEqual(target["status"], "ready")
                current = store.get_daily_story_progress(2, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(current)
                assert current is not None
                self.assertEqual(current["current_node_id"], "day_2_customer_1_arrival")
                historical_graph = store.get_daily_story_graph(1, old_version)
                self.assertIsNotNone(historical_graph)
                historical_progress = store.get_daily_story_progress(1, old_version)
                self.assertIsNotNone(historical_progress)
                assert historical_progress is not None
                self.assertEqual(historical_progress["status"], "completed")
                self.assertEqual(store.get_meta("bridge_ack:opening_day_2"), None)
                self.assertEqual(store.get_meta("break_pending_day_2"), None)
                self.assertIsNone(store.get_meta("bridge_order:order_day_2_3"))
                self.assertEqual(store.get_meta("player_shift_income"), "0")
                self.assertIsNotNone(next((event for event in store.list_events() if event["event_id"] == historical_event), None))
                self.assertIsNotNone(next((event for event in store.list_events() if event["event_id"] == historical_transcript), None))
                self.assertIsNone(next((event for event in store.list_events() if event["event_id"] == current_transcript), None))
                self.assertEqual(store.get_relationship("dana", "dorothy"), historical_relationship)

                # A second pass is a no-op and does not erase the newly-created graph.
                self.assertIsNone(store.migrate_incompatible_daily_story(2, DAILY_STORY_GRAPH_VERSION))
                self.assertIsNotNone(store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION))

    def test_candidate_generation_has_no_authoritative_world_effects(self) -> None:
        def snapshot(store: WorldStore) -> tuple:
            return (store.current_tick, store.list_agents(), store.list_relationships(),
                    store.list_goals(), store.list_memories(), store.scheduled_count())

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            with WorldStore(path) as store:
                create_demo_world(store, MockProvider(), seed=7)
                before = snapshot(store)
                original = store.list_events()
            self._prepare(path)
            with WorldStore(path) as store:
                self.assertEqual(snapshot(store), before)
                events = store.list_events()
                self.assertEqual(events[:len(original)], original)
                added = [event["event_type"] for event in events[len(original):]]
                self.assertCountEqual(added, ["public_world_event"] * 3 + ["character_story_stage"] * 6)

    def test_dialogue_scene_flow_contract_matches_vanilla_beats(self) -> None:
        pre_opening = ScenePackage(
            "flow_pre_opening",
            (
                SceneLine("line_1", "dana", "sprite_dana", "neutral", "外面又有新消息了。"),
                SceneLine("line_2", "jill", None, "neutral", "今晚总会有人说起。"),
                SceneLine("line_3", "dana", "sprite_dana", "neutral", "那就先听听他们怎么说。"),
                SceneLine("line_4", "jill", None, "neutral", "嗯，开门吧。"),
            ),
        )
        self.assertIs(
            scene_dialogue.validate_dialogue_scene_flow(
                pre_opening, scene_type="pre_opening"
            ),
            pre_opening,
        )
        order = DrinkOrder(
            "flow_order", "alma", "btini", "Brandtini", ("sweet",),
            AlcoholRequirement.REQUIRED, "Jill，一杯 Brandtini。",
        )
        arrival = ScenePackage(
            "flow_arrival",
            (
                SceneLine("line_1", "alma", "sprite_alma", "neutral", "客户资料又绕回我手里了。"),
                SceneLine("line_2", "jill", None, "neutral", "先把话说清楚。"),
                SceneLine("line_3", "alma", "sprite_alma", "neutral", "明早之前还得重新确认。"),
                SceneLine("line_4", "jill", None, "neutral", "先别替明天发愁。"),
                SceneLine("line_5", "alma", "sprite_alma", "neutral", order.display_text),
                SceneLine("line_6", "jill", None, "neutral", "好，我来做。"),
            ),
            order=order,
        )
        self.assertIs(
            scene_dialogue.validate_dialogue_scene_flow(
                arrival, scene_type="arrival_order", customer_id="alma"
            ),
            arrival,
        )
        reaction = ScenePackage(
            "flow_reaction",
            (
                SceneLine("line_1", "alma", "sprite_alma", "neutral", "这杯还行。"),
                SceneLine("line_2", "jill", None, "neutral", "嗯。"),
                SceneLine("line_3", "alma", "sprite_alma", "neutral", "明早还得再确认一次。"),
                SceneLine("departure", "alma", "sprite_alma", "neutral", "明早再确认吧。晚安，Jill。"),
            ),
        )
        self.assertIs(
            scene_dialogue.validate_dialogue_scene_flow(
                reaction, scene_type="service_reaction", customer_id="alma"
            ),
            reaction,
        )
        with self.assertRaisesRegex(ValueError, "closing beat"):
            scene_dialogue.validate_dialogue_scene_flow(
                ScenePackage(
                    "flow_invalid",
                    (
                        SceneLine("line_1", "alma", "sprite_alma", "neutral", "还没完。"),
                        SceneLine("line_2", "jill", None, "neutral", "嗯。"),
                        SceneLine("line_3", "alma", "sprite_alma", "neutral", "明早再确认。"),
                        SceneLine("line_4", "alma", "sprite_alma", "neutral", "回头再聊。"),
                    ),
                ),
                scene_type="service_reaction",
                customer_id="alma",
            )

    def test_only_the_served_result_branch_is_committed_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            provider = RecordingProvider()
            service = WorldSceneService(
                db_path,
                provider_factory=lambda: provider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            service.prepare_daily_story_graph(1)
            self._start_shift(service)
            arrival = self._start_order(service, "story")
            resolve_request = self._order_request(arrival, "story")
            resolution = service.resolve_order(resolve_request)
            self.assertEqual(resolution.result.category, ServiceCategory.EXACT)
            requested_recipe = next(
                recipe
                for recipe in DRINK_RECIPES
                if recipe.drink_id == arrival.order.requested_drink_id
            )
            self.assertEqual(resolution.income_delta, requested_recipe.price)
            self.assertEqual(service.resolve_order(resolve_request), resolution)

            with WorldStore(db_path) as store:
                commits = store.list_story_branch_commits()
                self.assertEqual(len(commits), 1)
                self.assertEqual(commits[0]["category"], "exact")
                self.assertEqual(
                    store.get_meta("player_shift_income"),
                    str(requested_recipe.price),
                )
                progress = store.get_daily_story_progress(
                    1, DAILY_STORY_GRAPH_VERSION
                )
                self.assertIsNotNone(progress)
                assert progress is not None
                self.assertEqual(progress["current_node_id"], commits[0]["result_node_id"])
                committed_scene_ids = {
                    event["payload"].get("scene_id")
                    for event in store.list_events()
                    if event["event_type"] == "agent_dialogue_completed"
                }
                self.assertNotIn(resolution.scene.scene_id, committed_scene_ids)

            service.ack_scene(self._ack(resolution.scene.scene_id, "story-ack-2", "continued_in_bar"))
            next_arrival = self._open(service, "second")
            self.assertIsNotNone(next_arrival.order)
            self.assertNotEqual(next_arrival.scene_id, arrival.scene_id)
            with WorldStore(db_path) as store:
                selected_memories = [
                    event
                    for event in store.list_events()
                    if event["event_type"] == "agent_dialogue_completed"
                    and event["payload"].get("scene_id") == resolution.scene.scene_id
                ]
                self.assertEqual(len(selected_memories), 1)
                graph_record = store.get_daily_story_graph(
                    1, DAILY_STORY_GRAPH_VERSION
                )
                assert graph_record is not None
                graph = DailyStoryGraph.from_dict(graph_record["graph"])
                unselected = {
                    node.scene.scene_id
                    for node in graph.nodes
                    if node.kind is StoryNodeKind.RESULT_DIALOGUE
                    and node.scene is not None
                    and node.scene.scene_id != resolution.scene.scene_id
                }
                remembered = {
                    event["payload"].get("scene_id")
                    for event in store.list_events()
                    if event["event_type"] == "agent_dialogue_completed"
                }
                self.assertTrue(unselected.isdisjoint(remembered))
            service.wait_for_background_generation()

    def test_provider_failure_uses_local_reaction_and_commits_order(self) -> None:
        class FailingReactionProvider(RecordingProvider):
            def generate_dialogue_line(self, context):
                raise BYOKTransportError("synthetic reaction transport failure")

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path, advance_minutes=0, daily_story_mode=True, allow_provider_fallback=False,
            )
            self.assertEqual(service.prepare_daily_story_graph(1).day_index, 1)
            self._start_shift(service)
            arrival = self._start_order(service, "fallback")
            request = self._order_request(arrival, "fallback")
            # Fail only the reaction. Do not assume how many times the factory was called.
            with patch.object(service, "provider_factory", return_value=FailingReactionProvider()) as factory:
                resolution = service.resolve_order(request)
                replay = service.resolve_order(request)
                factory.assert_called_once_with()
            self.assertEqual(resolution, replay)
            self.assertEqual(resolution.result.category, ServiceCategory.EXACT)
            self.assertTrue(resolution.scene.scene_id.startswith("day_1_customer_1_exact"))
            self.assertGreater(resolution.income_delta, 0)
            with WorldStore(db_path) as store:
                commits = store.list_story_branch_commits()
                self.assertEqual(len(commits), 1)
                served = [event for event in store.list_events() if event["event_type"] == "drink_served"]
                self.assertEqual(len(served), 1)
                fallback_events = [
                    event
                    for event in store.list_events()
                    if event["event_type"] == "dialogue_provider_fallback"
                ]
                self.assertEqual(len(fallback_events), 1)
                self.assertEqual(
                    fallback_events[0]["payload"]["error_type"],
                    "BYOKTransportError",
                )

    def test_sqlite_reopen_restores_valid_graph(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            expected = self._prepare(db_path)
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(
                    1, DAILY_STORY_GRAPH_VERSION
                )
                self.assertIsNotNone(record)
                assert record is not None
                restored = DailyStoryGraph.from_dict(record["graph"])
                self.assertEqual(restored, expected)
                self.assertEqual(store.list_daily_story_graphs(), [record])

    def test_fallback_reaction_covers_every_service_category(self) -> None:
        order = DrinkOrder(
            "order_boomlight",
            "alma",
            "boomlight",
            "Boomlight",
            ("strong",),
            AlcoholRequirement.REQUIRED,
            "Jill，一杯 Boomlight。",
        )
        for index, category in enumerate(ServiceCategory, start=1):
            result = WorldSceneService._candidate_result(order, category)
            scene = scene_dialogue.fallback_reaction(order, result, index)
            self.assertEqual(len(scene.lines), 3)
            self.assertEqual(scene.lines[0].speaker_id, "alma")
            self.assertTrue(scene.lines[0].text)

        long_topic = "市中心交通线路临时调整，施工封闭让两条常用线路绕开酒吧附近街区，预计几天内逐步恢复。"
        arrival = scene_dialogue.fallback_scene(
            {"event_id": 7, "event_type": "public_world_event", "actor_id": "alma", "target_id": "stella"},
            {"alma": "Alma", "stella": "Stella"},
            0,
            event_topic=long_topic,
        )
        self.assertLessEqual(max(len(line.text) for line in arrival.lines), 72)

    def test_fallback_reaction_uses_character_specific_short_beats(self) -> None:
        names = {"alma": "Alma", "sei": "Sei", "dorothy": "Dorothy"}
        event_ids = {item.event_key: index for index, item in enumerate(CODE_OWNED_DAY_ONE_EVENTS, start=1)}
        cases = (
            ("alma", "city_news_day_1_transit", "明早见客户的安排"),
            ("sei", "city_news_day_1_night_market", "明晚那条接人路线"),
            ("dorothy", "city_news_day_1_weather", "那场被积水耽误的约见"),
        )
        rendered: list[str] = []
        for customer, event_key, short_topic in cases:
            event = next(item for item in CODE_OWNED_DAY_ONE_EVENTS if item.event_key == event_key)
            perspective = narrative.perspective_for_event(
                event.to_dict() | {"event_id": event_ids[event_key]}, names, 0
            )
            order = DrinkOrder(
                f"order_{customer}", customer, "moonblast", "Moonblast",
                ("strong",), AlcoholRequirement.REQUIRED, "Jill，一杯 Moonblast。",
            )
            result = WorldSceneService._candidate_result(order, ServiceCategory.EXACT)
            scene = scene_dialogue.fallback_reaction(
                order, result, event_ids[event_key],
                event_topic=perspective.event_topic,
                personal_stake=perspective.personal_stake,
                unresolved_question=perspective.unresolved_question,
            )
            text = "\n".join(line.text for line in scene.lines)
            rendered.append(text)
            self.assertIn(short_topic, text)
            self.assertNotIn(perspective.event_topic, text)
            self.assertNotIn("回头再聊", text)
            self.assertNotIn("我先走了，" + perspective.event_topic, text)
            self.assertEqual(scene.lines[-1].line_id, "departure")
            self.assertLessEqual(max(len(line.text) for line in scene.lines), 72)
            self.assertNotRegex(text, r"story_arc_started|goal_id|arc_id")
        self.assertEqual(len(set(rendered)), 3)

    def test_first_entry_uses_ambient_text_and_prefetches_only_one_day(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            opening = service.open_scene(
                {
                    "protocol_version": 1,
                    "request_id": "ambient-open-1",
                    "client_session_id": "story-session-0001",
                }
            )
            self.assertTrue(opening.scene_id.startswith("opening_"))
            self.assertTrue(all(line.speaker_id is None for line in opening.lines))
            persisted_opening = opening.to_dict()
            transported_opening = opening.to_gamemaker_dict()
            self.assertIsNone(persisted_opening["lines"][0]["speaker_id"])
            self.assertIsNone(persisted_opening["lines"][0]["portrait_id"])
            self.assertEqual(transported_opening["lines"][0]["speaker_id"], "")
            self.assertEqual(transported_opening["lines"][0]["portrait_id"], "")
            service.ack_scene(
                self._ack(opening.scene_id, "ambient-ack-1", "continued_in_bar")
            )
            # Entry builds only the local skeleton; no next-day graph or
            # provider dialogue is prefetched.
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record["status"], "ready")

            doorbell = service.open_scene(
                {
                    "protocol_version": 1,
                    "request_id": "ambient-open-2",
                    "client_session_id": "story-session-0001",
                }
            )
            self.assertEqual(doorbell.lines[0].text, "门铃响了。")
            self.assertIsNone(doorbell.lines[0].speaker_id)
            service.ack_scene(
                self._ack(doorbell.scene_id, "ambient-ack-2", "continued_in_bar")
            )
            with WorldStore(db_path) as store:
                self.assertEqual(
                    [item["day_index"] for item in store.list_daily_story_graphs()],
                    [1],
                )
                self.assertFalse(
                    any(
                        event["event_type"] == "agent_dialogue_completed"
                        and event["payload"].get("scene_id")
                        in {opening.scene_id, doorbell.scene_id}
                        for event in store.list_events()
                    )
                )
            service.wait_for_background_generation()

    def test_first_scene_transcript_is_complete_and_ack_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            scene = service.open_scene(
                {
                    "protocol_version": 1,
                    "request_id": "transcript-open-1",
                    "client_session_id": "transcript-session",
                }
            )
            ack = self._ack(scene.scene_id, "transcript-ack-1", "continued_in_bar")
            ack["client_session_id"] = "transcript-session"
            service.ack_scene(ack)
            service.ack_scene(ack)
            with WorldStore(db_path) as store:
                records = [
                    event for event in store.list_events()
                    if event["event_type"] == "dialogue_transcript"
                ]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["payload"]["scene_id"], scene.scene_id)
            self.assertEqual(records[0]["payload"]["story_day"], 1)
            self.assertEqual(
                records[0]["payload"]["lines"],
                [
                    {
                        "line_id": line.line_id,
                        "speaker_id": line.speaker_id or "",
                        "text": line.text,
                    }
                    for line in scene.lines
                ],
            )

    def test_generation_failure_is_reported_before_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"

            def failing_factory():
                raise RuntimeError("private diagnostic")

            reports: list[tuple[str, Exception]] = []

            service = WorldSceneService(
                db_path,
                provider_factory=failing_factory,
                error_reporter=lambda operation, error: reports.append(
                    (operation, error)
                ),
                advance_minutes=0,
                daily_story_mode=True,
            )
            self._start_shift(service)
            arrival = self._open(service, "failure")
            self.assertIsNotNone(arrival.order)
            self.assertTrue(
                any(
                    operation == "pre-opening dialogue provider fallback"
                    for operation, _ in reports
                )
            )
            self.assertTrue(
                any(
                    operation == "arrival dialogue provider fallback"
                    for operation, _ in reports
                )
            )
            with WorldStore(db_path) as store:
                record = store.get_daily_story_graph(1, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record["status"], "ready")

    def _play_to_settlement(self, service: WorldSceneService, day: int = 1) -> tuple[ScenePackage, int]:
        self.assertEqual(service.prepare_story_day({})["world_day"], day)
        service.wait_for_background_generation()
        self._start_shift(service, day)
        income = 0
        for index in (1, 2, 3):
            if index == 3:
                self._continue_scene(service, f"break_day_{day}")
            _, resolution = self._serve_customer(service, f"{day}-{index}")
            self.assertGreater(resolution.income_delta, 0)
            income += resolution.income_delta
            self.assertEqual(resolution.scene.lines[-1].line_id, "departure")
            self.assertEqual(resolution.scene.lines[-1].speaker_id, resolution.result.customer_id)
        self._continue_scene(service, f"closing_day_{day}")
        settlement = self._open(service, f"settlement-{day}")
        self.assertEqual(settlement.scene_id, f"settlement_day_{day}")
        self.assertIn(f"¥{income}", settlement.lines[0].text)
        return settlement, income

    def _assert_settled_once(self, path: Path, income: int) -> None:
        with WorldStore(path) as store:
            self.assertEqual(store.get_meta("current_story_day"), "2")
            self.assertEqual(store.get_meta("last_completed_story_day"), "1")
            self.assertEqual(store.get_meta("shift_phase"), "playing")
            self.assertEqual(store.get_meta("player_shift_income"), "0")
            self.assertEqual(store.get_meta("player_shift_income_day_1"), str(income))
            self.assertEqual(store.event_counts()["player_shift_completed"], 1)
            self.assertEqual(store.current_tick, DAY_MINUTES)
            receipt = next(store.iter_events("player_shift_completed"))
            self.assertGreater(receipt["payload"]["agent_turns"], 0)
            self.assertIsNone(store.pop_next_scheduled(store.current_tick))

    def test_settlement_failure_rolls_back_the_whole_day_before_retry(self) -> None:
        advance = SimulationEngine.advance_to

        def interrupt(engine, tick):
            advance(engine, tick)
            raise RuntimeError("lost power")

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True)
            scene, income = self._play_to_settlement(service)
            request = self._ack(scene.scene_id, "settle", "continued_in_bar")
            with WorldStore(path) as store:
                before = store.dump_state()
                queued = store.scheduled_count()
            with patch.object(SimulationEngine, "advance_to", interrupt):
                with self.assertRaisesRegex(RuntimeError, "lost power"):
                    service.ack_scene(request)
            with WorldStore(path) as store:
                self.assertEqual(store.dump_state(), before)
                self.assertEqual(store.scheduled_count(), queued)
                self.assertEqual(store.get_meta("player_shift_income"), str(income))
            service.ack_scene(request)
            service.ack_scene(request)
            self._assert_settled_once(path, income)

    def test_fatigue_and_money_change_visits_only_before_the_shift_is_ready(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            with WorldStore(path) as store:
                store.set_meta("current_story_day", 4)
            scene, _ = self._play_to_settlement(service, 4)
            service.ack_scene(self._ack(scene.scene_id, "end-4", "continued_in_bar"))
            with WorldStore(path) as store:
                def visits():
                    return [event["actor_id"] for event in story_sources.daily_sources(store, 5)]

                for agent in store.list_agents():
                    store.update_agent(replace(agent, money=50, fatigue=0, location="home"))
                self.assertEqual(visits(), ["dorothy", "alma", "sei"])
                alma = store.get_agent("alma")
                for change in ({"fatigue": 0.95}, {"money": 0}):
                    with self.subTest(change=change):
                        store.update_agent(replace(alma, **change))
                        self.assertEqual(visits(), ["dorothy", "sei", "stella"])
                graph = service.prepare_daily_story_skeleton(5)
                store.update_agent(alma)
                self.assertEqual(service.prepare_daily_story_skeleton(5), graph)

    def test_guest_finishes_the_issued_story_after_restart_even_if_later_events_arrive(self) -> None:
        class RepeatingProvider(RecordingProvider):
            def generate_dialogue_line(self, context):
                end = "。" if context.turn_index else "！"
                return DialogueLineDraft("neutral", "答应别人的事，我没做到" + end)

        for mode in ("local", "agent"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "world.sqlite3"
                with WorldStore(path) as store:
                    create_demo_world(store, MockProvider())
                    store.set_meta("current_story_day", 5)
                    store.set_meta("last_completed_story_day", 4)
                    now = 4 * DAY_MINUTES
                    store.set_current_tick(now)
                    store.append_event(now - 10, "promise_broken", "alma", "sei", {"summary": "hidden"})
                    store.append_event(now - 9, "worked", "sei")
                    store.append_event(now - 8, "message_sent", "dorothy")
                    store.append_event(now - 7, "promise_made", "alma", "sei", {"due_tick": now - 1})

                def reopen():
                    return WorldSceneService(path, daily_story_mode=True, experience_mode=mode,
                                             provider_factory=RepeatingProvider)

                bar = reopen()
                self._start_shift(bar, 5)
                scene = self._start_order(bar, "promise")
                self.assertEqual(scene.order.customer_id, "alma")
                self.assertIn("没做到", scene.lines[0].text)
                with WorldStore(path) as store:
                    store.append_event(now, "worked", "alma")
                    if mode == "agent":
                        # This provider repeats its first reply. The scene should fall back once.
                        receipt = next(store.iter_events("dialogue_validation_fallback"))
                        self.assertEqual(receipt["payload"]["reason"], "repeated_dialogue")
                resumed = reopen()
                self.assertEqual(self._open(resumed, "again"), scene)
                request = self._order_request(scene, "promise")
                result = resumed.resolve_order(request)
                self.assertEqual(reopen().resolve_order(request), result)
                self.assertIn("补救", result.scene.lines[1].text)
                self.assertIn("对不起", result.scene.lines[-1].text)
                text = "".join(line.text for line in (*scene.lines, *result.scene.lines))
                self.assertNotRegex(text, "Sei|hidden|路线|上完了|promise_broken")

    def test_return_visit_recalls_only_what_the_guest_said_on_a_completed_shift(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            bar = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            settlement, _ = self._play_to_settlement(bar)
            visit = {"event_type": "visited_bar", "actor_id": "dorothy"}
            with WorldStore(path) as store:
                self.assertIsNone(story_sources.visit_event(store, 5, visit)["recall"])
            bar.ack_scene(self._ack(settlement.scene_id, "settle", "continued_in_bar"))
            with WorldStore(path) as store:
                def recall(day=5, **changes):
                    return story_sources.visit_event(store, day, visit | changes)["recall"]

                self.assertIsNone(recall(2))
                self.assertIn("积水", recall(3).prompt)
                self.assertIn("积水", recall(6).prompt)
                self.assertIsNone(recall(7))
                self.assertIsNone(recall(actor_id="alma"))
                self.assertIsNone(recall(event_type="worked"))

                scene_id = next(v.scene_id for v in store.recent_visit_sources(5) if v.guest == "dorothy")
                receipt = "dialogue_transcript:" + scene_id
                original = store.meta_record(receipt)
                for changes in ({"story_day": 2}, {"scene_id": "other"}, {"lines": None},
                                {"lines": [{"speaker_id": "jill", "text": "积水"}]},
                                {"lines": [{"speaker_id": "dorothy", "text": "换个话题。"}]}):
                    store.set_meta_record(receipt, **(original | changes))
                    self.assertIsNone(recall(), changes)
                store.set_meta(receipt, "")
                self.assertIsNone(recall())

    def test_return_story_survives_reopen_and_does_not_replace_the_order(self) -> None:
        for mode in ("local", "agent"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "world.sqlite3"
                bar = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
                for day in range(1, 5):
                    settlement, _ = self._play_to_settlement(bar, day)
                    bar.ack_scene(self._ack(settlement.scene_id, f"settle-{day}", "continued_in_bar"))
                provider = RecordingProvider()

                def reopen():
                    return WorldSceneService(path, daily_story_mode=True, experience_mode=mode,
                                             provider_factory=lambda: provider)

                bar = reopen()
                self._start_shift(bar, 5)
                arrival = self._start_order(bar, "back")
                self.assertEqual(arrival.order.customer_id, "dorothy")
                self.assertEqual([line.speaker_id for line in arrival.lines[:4]], ["dorothy", "jill"] * 2)
                self.assertIn("积水", arrival.lines[1].text)
                self.assertEqual(arrival.lines[2].line_id, "recall_guest")
                self.assertNotIn("积水", arrival.order.display_text)
                self.assertIn("凳子", arrival.lines[0].text)
                if mode == "agent":
                    self.assertEqual(arrival.lines[-2].text, arrival.order.display_text)
                    self.assertEqual(provider.player_contexts[-1].transcript[2].text, arrival.lines[2].text)
                calls = provider.dialogue_calls + provider.player_calls
                self.assertEqual(self._open(reopen(), "reload"), arrival)
                self.assertEqual(calls, provider.dialogue_calls + provider.player_calls)
                request = self._order_request(arrival, "back")
                result = reopen().resolve_order(request)
                self.assertEqual(result, reopen().resolve_order(request))
                self.assertGreater(result.income_delta, 0)
                self.assertEqual(len(result.scene.lines), 5 if mode == "agent" else 2)
                if mode == "local":
                    self.assertTrue(result.scene.lines[0].text.startswith(result.result.beverage_name + "。"))
                self.assertEqual(result.scene.lines[-2].speaker_id, "jill")
                self.assertIn("认出你", result.scene.lines[-2].text)
                self.assertIn("小凳子", result.scene.lines[-1].text)
                self.assertEqual(result.scene.lines[-1].line_id, "departure")

    def test_familiar_story_can_end_with_two_earlier_actions_but_never_private_details(self) -> None:
        with tempfile.TemporaryDirectory() as root, WorldStore(Path(root) / "world.db") as store:
            create_demo_world(store, MockProvider())
            store.set_current_tick(10 * DAY_MINUTES)
            now = store.current_tick
            store.append_event(now - DAY_MINUTES, "conversation", "sei")
            store.append_event(now - 90, "travelled", "sei", payload={"location": "hidden"})
            store.append_event(now - 70, "message_sent", "sei", "alma", {"summary": "hidden"})
            store.append_event(now - 60, "conversation", "stella")
            store.append_event(now - 50, "promise_made", "sei", "alma")
            source = store.get_event(store.append_event(now - 30, "worked", "sei"))
            store.append_event(now - 10, "rested", "sei")
            # Even a late record with a backdated tick cannot rewrite the issued story.
            store.append_event(now - 40, "conversation", "sei")
            history = [ServedVisit(i + 1, "sei", "worked", i, "", "exact", "scloud", 0, None)
                       for i in range(len(off_duty.TOPICS["worked"]))]
            with patch.object(store, "recent_visit_sources", return_value=history):
                visit = story_sources.visit_event(store, 11, source)
                self.assertEqual(visit["earlier_actions"], ("travelled", "message_sent"))
                self.assertIsNone(off_duty.lead_in(visit, [(1, "worked"), (1, "travelled"), (1, "rested")]))
                script = off_duty.for_event(visit)
                self.assertLess(script.goodbye.index("赶了段路"), script.goodbye.index("发了条消息"))
                self.assertNotRegex(script.goodbye, "hidden|alma|休息|聊天|承诺")
                frozen = json.loads(json.dumps(off_duty.choices(visit)))
                self.assertEqual(off_duty.for_event(source | frozen), script)
                history.append(history[0]._replace(day=10, kind="rested", earlier=("travelled", "worked")))
                self.assertNotIn("earlier_actions", story_sources.visit_event(store, 11, source))

    def test_visit_avoids_yesterdays_topic_and_another_guests_topic(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            with WorldStore(path) as store:
                create_demo_world(store, MockProvider())
                store.set_meta("current_story_day", 5)
                store.set_meta("last_completed_story_day", 4)
                now = 4 * DAY_MINUTES
                store.set_current_tick(now)
                for guest in ("alma", "sei", "dorothy"):
                    store.append_event(now, "worked", guest)
            service = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            scene, _ = self._play_to_settlement(service, 5)
            service.ack_scene(self._ack(scene.scene_id, "settle", "continued_in_bar"))
            with WorldStore(path) as store:
                options = {
                    guest: [dict(actor_id=guest, event_type=kind, tick=store.current_tick)
                            for kind in ("worked", "message_sent", "rested")]
                    for guest in ("alma", "sei")
                }
                choices = story_sources._visit_topics(store, 6, options)
                self.assertEqual([event["event_type"] for event in choices], ["message_sent", "rested"])
                # The second guest cannot switch. The first can still tell another story.
                options["sei"] = [options["sei"][1]]
                choices = story_sources._visit_topics(store, 6, options)
                self.assertEqual([event["event_type"] for event in choices], ["rested", "message_sent"])
                # If work is the only real option, tell a different part of it.
                work = options["alma"][0]
                self.assertEqual(story_sources.visit_event(store, 5, work)["dialogue_variant"], 0)
                self.assertEqual(story_sources.visit_event(store, 6, work)["dialogue_variant"], 1)

    def test_first_shift_and_stale_news_have_distinct_opening_sources(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, experience_mode="local")
            self._start_shift(service)
            first = self._start_order(service, "files")
            self.assertIn("客户的资料", first.lines[0].text)
            result = service.resolve_order(self._order_request(first, "files"))
            self.assertIn("客户", result.scene.lines[1].text)
            self.assertIn("信", result.scene.lines[-1].text)

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            with WorldStore(path) as store:
                store.set_meta("current_story_day", 13)
            service = WorldSceneService(path, daily_story_mode=True)
            self._start_shift(service, 13)
            with WorldStore(path) as store:
                lines = store.meta_record("bridge_scene_payload:pre_opening_day_13")["lines"]
                self.assertNotIn("旧城区电力检查结束", "".join(line["text"] for line in lines))

    def test_unscripted_visits_wait_for_settlement_and_survive_reopening(self) -> None:
        plans = []
        for mode, prefetch in (("local", 0), ("agent", 1)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "world.sqlite3"
                provider = RecordingProvider()
                service = WorldSceneService(
                    path, daily_story_mode=True, experience_mode=mode, prefetch_days=prefetch,
                    provider_factory=lambda: provider,
                )
                with patch.object(provider, "decide", wraps=provider.decide) as decide:
                    for day in range(1, 5):
                        scene, _ = self._play_to_settlement(service, day)
                        if day == 4:
                            with WorldStore(path) as store:
                                self.assertIsNone(store.get_daily_story_graph(5, service._story_graph_version()))
                                if prefetch:
                                    self.assertEqual(store.meta_record("background_generation:5")["node_count"], 0)
                        service.ack_scene(self._ack(scene.scene_id, f"end-{day}", "continued_in_bar"))
                    decide.assert_not_called()
                graph = service.prepare_daily_story_skeleton(5)
                guests = [graph.node(node).customer_id for node in graph.arrival_ids]
                with WorldStore(path) as store:
                    self.assertEqual(graph.source_tick, 4 * DAY_MINUTES)
                    self.assertEqual(len(set(guests)), MAX_DAILY_CUSTOMERS)
                    self.assertNotIn(guests[0], store.served_orders(4))
                    self.assertEqual([store.get_event(key)["actor_id"] for key in graph.source_event_ids], guests)
                    self.assertGreater(store.event_counts().get("invitation_kept", 0), 0)
                    self.assertTrue(any(r.trust != 0.12 for r in store.list_relationships()))
                    headline = story_sources.public_event_for_day(store, 5)["payload"]["headline"]
                if mode == "agent":
                    provider.dialogue_contexts.clear()
                    self._start_shift(service, 5)
                    self.assertTrue(provider.dialogue_contexts)
                    for turn in provider.dialogue_contexts:
                        self.assertIn(headline, turn.premise)
                        self.assertNotIn(graph.node(graph.entry_node_id).topic, turn.premise)
                reopened = WorldSceneService(path, daily_story_mode=True, experience_mode=mode)
                self.assertEqual(reopened.prepare_daily_story_skeleton(5), graph)
                plans.append(guests)
        self.assertEqual(plans[0], plans[1])

    def test_completed_shift_opens_next_day_without_requiring_save(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, advance_minutes=0)
            settlement, income = self._play_to_settlement(service)
            service.ack_scene(self._ack(settlement.scene_id, "settle", "continued_in_bar"))
            self.assertEqual(self._open(service, "next").scene_id, "opening_day_2")
            self._assert_settled_once(path, income)

    def test_apartment_prepare_recovers_lost_settlement_ack(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "world.sqlite3"
            service = WorldSceneService(path, daily_story_mode=True, advance_minutes=0)
            settlement, income = self._play_to_settlement(service)
            # Simulate leaving the bar with the settlement displayed but not acknowledged.
            resumed = WorldSceneService(path, daily_story_mode=True, advance_minutes=0)
            self.assertEqual(resumed.prepare_story_day({"request_id": "recover"})["world_day"], 2)
            self._assert_settled_once(path, income)
            resumed.ack_scene(self._ack(settlement.scene_id, "late", "continued_in_bar"))
            self._assert_settled_once(path, income)

    def test_stage_ten_save_gate_is_released_when_story_is_prepared(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "world.sqlite3"
            with WorldStore(db_path) as store:
                store.set_meta("current_story_day", 2)
                store.set_meta("last_completed_story_day", 1)
                store.set_meta("shift_phase", "save_required")
            service = WorldSceneService(
                db_path,
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            prepared = service.prepare_story_day(
                {
                    "protocol_version": 1,
                    "request_id": "legacy-gate-prepare",
                    "client_session_id": "legacy-gate-session",
                }
            )
            self.assertEqual(prepared["world_day"], 2)
            self.assertEqual(prepared["shift_phase"], "playing")
            with WorldStore(db_path) as store:
                self.assertEqual(store.get_meta("shift_phase"), "playing")


if __name__ == "__main__":
    unittest.main()
