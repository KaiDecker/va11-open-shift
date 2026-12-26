from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from open_shift import narrative, story_sources
from open_shift.bridge import BridgeApplication, BridgeConfig, BridgeError
from open_shift.providers import MockProvider
from open_shift.world_bridge import (
    SCHEDULED_PUBLIC_EVENT_VERSION,
    _SCHEDULED_PUBLIC_EVENTS,
    WorldSceneService,
    select_scheduled_public_event,
)
from open_shift.store import WorldStore
from open_shift.story_graph import DAILY_STORY_GRAPH_VERSION
from open_shift.world_events import (
    CHARACTER_STORY_ARCS,
    CITY_EVENT_CHAINS,
    CODE_OWNED_DAY_ONE_EVENTS,
    EVENT_AGENTS,
    EVENT_CATEGORIES,
    EVENT_STATUSES,
    PublicWorldEvent,
    character_story_arcs_for_day,
)


TOKEN = "world-event-test-token"


class WorldEventTests(unittest.TestCase):
    @staticmethod
    def _event(summary: str = "公共交通暂时绕开两个街区。") -> PublicWorldEvent:
        return PublicWorldEvent(
            "district_transit_alert",
            "city",
            "developing",
            "市中心交通线路临时调整",
            summary,
            ("alma", "stella"),
        )

    def test_prefetched_news_stays_out_of_current_shift_until_the_day_changes(self) -> None:
        tomorrow = self._event()

        class Provider(MockProvider):
            def generate_world_event_candidates(self, day, context):
                return (tomorrow,)

        for mode in ("local", "agent"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "world.sqlite3"
                service = WorldSceneService(
                    path, daily_story_mode=True, experience_mode=mode, prefetch_days=1,
                    provider_factory=Provider,
                )
                service.prepare_story_day({})
                service.wait_for_background_generation(5)
                expected = tomorrow if mode == "agent" else select_scheduled_public_event(2, 7)
                keys = {item["event_key"] for item in service.tablet_feed({"limit": 8})["items"]}
                self.assertEqual(keys, {event.event_key for event in CODE_OWNED_DAY_ONE_EVENTS})
                with WorldStore(path) as store:
                    self.assertIsNotNone(store.public_event(expected.event_key))
                    headline = story_sources.public_event_for_day(store, 1)
                    self.assertIn(headline["payload"]["event_key"], keys)
                    context = story_sources.generation_context(store, 1, 7)
                    self.assertNotIn(expected.event_key, {item["event_key"] for item in context["recent_events"]})
                    self.assertTrue(all(
                        row["payload"].get("stage_day", 1) == 1
                        for row in story_sources.visible_events(store, 1)
                    ))
                    store.set_meta("current_story_day", 2)
                    self.assertEqual(story_sources.public_event_for_day(store, 2)["payload"], expected.to_dict())
                keys = {item["event_key"] for item in service.tablet_feed({"limit": 8})["items"]}
                self.assertIn(expected.event_key, keys)
                self.assertIn("old_town_power_route_stage_2", keys)

    def test_future_provider_choice_cannot_change_today_customer_rotation(self) -> None:
        event = self._event()

        class Provider(MockProvider):
            def generate_world_event_candidates(self, day, context):
                return (event,)

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3")
            with WorldStore(service.db_path) as store:
                first = store.append_event(0, "talked", "alma", "dana")
                service._ensure_scheduled_public_event(store, Provider(), day=13)
                self.assertEqual(story_sources.daily_sources(store, 12)[0]["event_id"], first)
                self.assertEqual(story_sources.daily_sources(store, 13)[0]["payload"], event.to_dict())

    def test_legacy_schedule_receipt_wins_before_requesting_provider(self) -> None:
        chosen = _SCHEDULED_PUBLIC_EVENTS[2][0]

        class Provider(MockProvider):
            calls = 0

            def generate_world_event_candidates(self, day, context):
                self.calls += 1
                return ()

        provider = Provider()
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3")
            with WorldStore(service.db_path) as store:
                event_id = store.append_event(0, "public_world_event", "alma", payload=chosen.to_dict())
                store.set_meta_record(f"scheduled_public_event:{chosen.event_key}", event_id=event_id)
                self.assertIsNone(story_sources.public_event_for_day(store, 1))
                service._ensure_scheduled_public_event(store, provider, day=2)
                self.assertEqual(provider.calls, 0)
                self.assertEqual(store.event_counts(), {"public_world_event": 1})
                self.assertEqual(story_sources.public_event_for_day(store, 2)["event_id"], event_id)

    def test_late_provider_failure_does_not_replace_accepted_receipt(self) -> None:
        event = self._event()
        started = threading.Event()
        release = threading.Event()

        class LateFailure(MockProvider):
            def generate_world_event_candidates(self, day, context):
                started.set()
                release.wait(5)
                raise RuntimeError("delayed failure")

        class Accepted(MockProvider):
            def generate_world_event_candidates(self, day, context):
                return (event,)

        with tempfile.TemporaryDirectory() as temp_dir, ThreadPoolExecutor(max_workers=1) as pool:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3")

            def select(provider):
                with WorldStore(service.db_path) as store:
                    service._ensure_scheduled_public_event(store, provider, day=2)

            future = pool.submit(select, LateFailure())
            try:
                self.assertTrue(started.wait(2))
                select(Accepted())
            finally:
                release.set()
            future.result(timeout=5)
            with WorldStore(service.db_path) as store:
                self.assertEqual(store.meta_record("llm_public_event_attempt:2")["status"], "accepted")
                self.assertIsNone(store.get_meta("scheduled_public_event_selection:2"))
                self.assertEqual(store.event_counts(), {"public_world_event": 1})

    def test_story_and_tablet_do_not_replay_unrelated_transcript_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", daily_story_mode=True)
            with WorldStore(service.db_path) as store, store.transaction():
                for index in range(100):
                    store.append_event(0, "dialogue_transcript", None, payload={
                        "story_day": 1, "scene_id": f"legacy_{index}", "lines": [],
                    })
            with patch.object(WorldStore, "list_events", side_effect=AssertionError("full event scan")):
                service.prepare_story_day({})
                self.assertEqual(len(service.tablet_feed({"limit": 1})["items"]), 1)
                scene = service.open_scene({"request_id": "opening"})
                service.ack_scene({
                    "scene_id": scene.scene_id, "request_id": "ack-opening",
                    "client_session_id": "session", "outcome": "continued_in_bar",
                })
                with WorldStore(service.db_path) as store:
                    service._persist_dialogue_transcript(store, story_day=1, scene_id="legacy_99", lines=[])
                    self.assertEqual(store.event_counts()["dialogue_transcript"], 101)
                    self.assertIsNotNone(store.get_meta("dialogue_transcript:legacy_99"))

    def test_public_event_is_idempotent_and_shared_with_tablet(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            event_id = service.publish_public_world_event(self._event())
            self.assertEqual(service.publish_public_world_event(self._event()), event_id)
            feed = service.tablet_feed({"limit": 5})
            self.assertEqual(feed["world_day"], 1)
            self.assertEqual(len(feed["items"]), 1)
            item = feed["items"][0]
            self.assertEqual(item["event_id"], event_id)
            self.assertEqual(item["event_key"], "district_transit_alert")
            self.assertEqual(item["affected_agents"], ["alma", "stella"])
            premise = narrative.event_premise(
                {
                    "event_id": event_id,
                    "event_type": "public_world_event",
                    "actor_id": "alma",
                    "target_id": None,
                    "payload": self._event().to_dict(),
                },
                {"alma": "Alma", "stella": "Stella"},
                0,
            )
            self.assertIn("市中心交通线路临时调整", premise)
            self.assertIn("公共交通", premise)

    def test_supported_provider_candidates_are_persisted_and_replayed(self) -> None:
        event = PublicWorldEvent(
            "llm_transit_update",
            "city",
            "active",
            "夜班公交临时改道",
            "施工让夜班公交今晚绕开酒吧所在街区。",
            ("alma", "stella"),
        )

        class CandidateProvider(MockProvider):
            calls = 0

            def generate_public_world_event_candidates(self, day, context):
                type(self).calls += 1
                return (event,)

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                path, provider_factory=CandidateProvider, advance_minutes=0
            )
            with WorldStore(path) as store:
                store.set_meta("current_story_day", "2")
            service.prepare_story_day({"request_id": "candidate-1"})
            service.prepare_story_day({"request_id": "candidate-2"})
            with WorldStore(path) as store:
                self.assertEqual(CandidateProvider.calls, 1)
                receipt = json.loads(store.get_meta("llm_public_event_candidates:2"))
                selection = json.loads(store.get_meta("llm_public_event_selection:2"))
                self.assertEqual(receipt["candidates"][0]["event_key"], event.event_key)
                self.assertEqual(selection["event_key"], event.event_key)
                records = [item for item in store.list_events() if item["event_type"] == "public_world_event"]
                self.assertEqual(len(records), 1)

    def test_provider_error_diagnostics_are_type_only_in_timing_and_meta(self) -> None:
        class LeakyProvider(MockProvider):
            def generate_public_world_event_candidates(self, day, context):
                raise RuntimeError("API key=secret-key prompt=private model response")

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            timing = Path(temp_dir) / "timing.log"
            service = WorldSceneService(
                path, provider_factory=LeakyProvider, advance_minutes=0
            )
            with WorldStore(path) as store:
                store.set_meta("current_story_day", "2")
            with patch.dict(os.environ, {"OPEN_SHIFT_TIMING_LOG": str(timing)}):
                service.prepare_story_day({"request_id": "safe-error-1"})
            timing_text = timing.read_text(encoding="utf-8")
            self.assertNotIn("secret-key", timing_text)
            self.assertNotIn("private model response", timing_text)
            with WorldStore(path) as store:
                attempt = json.loads(store.get_meta("llm_public_event_attempt:2") or "{}")
            self.assertEqual(attempt.get("status"), "fallback")
            self.assertEqual(attempt.get("error_type"), "RuntimeError")
            self.assertNotIn("error_detail", attempt)

    def test_supported_provider_can_persist_day_thirteen_candidates(self) -> None:
        event = PublicWorldEvent(
            "llm_day_13_transit",
            "city",
            "developing",
            "凌晨线路临时调整",
            "运营方把一条凌晨线路改到旧城区，预计只持续几天。",
            ("alma", "sei"),
        )

        class CandidateProvider(MockProvider):
            calls = 0

            def generate_world_event_candidates(self, day, context):
                type(self).calls += 1
                return (event,)

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                path, provider_factory=CandidateProvider, advance_minutes=0
            )
            with WorldStore(path) as store:
                store.set_meta("current_story_day", "13")
            service.prepare_story_day({"request_id": "day-13-1"})
            service.prepare_story_day({"request_id": "day-13-2"})
            with WorldStore(path) as store:
                self.assertEqual(CandidateProvider.calls, 1)
                candidates = json.loads(
                    store.get_meta("llm_public_event_candidates:13")
                )
                selection = json.loads(
                    store.get_meta("llm_public_event_selection:13")
                )
                self.assertEqual(
                    candidates["candidates"][0]["event_key"], event.event_key
                )
                self.assertEqual(selection["event_key"], event.event_key)
                records = [
                    item
                    for item in store.list_events()
                    if item["event_type"] == "public_world_event"
                ]
                self.assertEqual(len(records), 1)

    def test_invalid_provider_candidates_fall_back_to_code_pool(self) -> None:
        class InvalidProvider(MockProvider):
            calls = 0

            def generate_public_world_event_candidates(self, day, context):
                type(self).calls += 1
                return [{"events": []}]

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(
                path, provider_factory=InvalidProvider, advance_minutes=0
            )
            with WorldStore(path) as store:
                store.set_meta("current_story_day", "2")
            service.prepare_story_day({"request_id": "fallback-1"})
            service.prepare_story_day({"request_id": "fallback-2"})
            with WorldStore(path) as store:
                self.assertEqual(InvalidProvider.calls, 1)
                self.assertIsNone(store.get_meta("llm_public_event_selection:2"))
                self.assertEqual(
                    json.loads(store.get_meta("llm_public_event_attempt:2"))["status"],
                    "fallback",
                )
                self.assertIsNotNone(store.get_meta("scheduled_public_event_selection:2"))
                records = [item for item in store.list_events() if item["event_type"] == "public_world_event"]
                self.assertEqual(len(records), 1)

    def test_reusing_world_event_key_with_changed_content_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            service.publish_public_world_event(self._event())
            with self.assertRaisesRegex(BridgeError, "different content"):
                service.publish_public_world_event(self._event("线路已经恢复。"))

    def test_authenticated_tablet_feed_endpoint_is_strict_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            service.publish_public_world_event(self._event())
            app = BridgeApplication(
                BridgeConfig(token=TOKEN, port=0),
                tablet_feed_handler=service.tablet_feed,
            )
            headers = {"X-Open-Shift-Token": TOKEN}
            request = {
                "protocol_version": 1,
                "request_id": "tablet-feed-1",
                "client_session_id": "tablet-session-1",
                "limit": 5.0,
            }
            first = app.handle(
                "POST", "/v1/tablet/feed", headers, json.dumps(request).encode()
            )
            replay = app.handle(
                "POST", "/v1/tablet/feed", headers, json.dumps(request).encode()
            )
            self.assertEqual(first.status, 200)
            self.assertEqual(replay.body, first.body)
            self.assertEqual(first.body["items"][0]["event_key"], "district_transit_alert")
            invalid = dict(request)
            invalid["request_id"] = "tablet-feed-2"
            invalid["limit"] = 9
            rejected = app.handle(
                "POST", "/v1/tablet/feed", headers, json.dumps(invalid).encode()
            )
            self.assertEqual(rejected.status, 400)
            self.assertEqual(rejected.body["error"]["code"], "invalid_feed_limit")

    def test_scheduled_catalogue_is_bounded_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            with service._lock:
                from open_shift.store import WorldStore

                with WorldStore(service.db_path) as store:
                    store.set_meta("current_story_day", "2")
                    service._ensure_scheduled_public_event(store)
                    service._ensure_scheduled_public_event(store)
            feed = service.tablet_feed({"limit": 8})
            self.assertEqual(len(feed["items"]), 1)
            self.assertEqual(
                feed["items"][0]["event_key"],
                select_scheduled_public_event(2, 7).event_key,
            )

    def test_scheduled_event_selection_is_versioned_and_reproducible(self) -> None:
        first = select_scheduled_public_event(2, 7)
        self.assertIsNotNone(first)
        self.assertEqual(first, select_scheduled_public_event(2, 7))
        self.assertNotEqual(
            first,
            select_scheduled_public_event(2, 7, version="stage26-candidate-pool-v2"),
        )
        self.assertGreater(
            len({select_scheduled_public_event(2, seed).event_key for seed in range(1, 32)}),
            1,
        )
        self.assertGreater(
            len({select_scheduled_public_event(day, 7).event_key for day in range(2, 13)}),
            1,
        )
        self.assertEqual(
            SCHEDULED_PUBLIC_EVENT_VERSION,
            "stage26-candidate-pool-v1",
        )

    def test_scheduled_catalogue_covers_days_two_to_twelve_with_valid_unique_events(self) -> None:
        self.assertEqual(set(_SCHEDULED_PUBLIC_EVENTS), set(range(2, 13)))
        self.assertTrue(all(len(events) >= 3 for events in _SCHEDULED_PUBLIC_EVENTS.values()))
        events = [
            event
            for day_events in _SCHEDULED_PUBLIC_EVENTS.values()
            for event in day_events
        ]
        self.assertEqual(len({event.event_key for event in events}), len(events))
        self.assertTrue(all(event.category in EVENT_CATEGORIES for event in events))
        self.assertTrue(all(event.status in EVENT_STATUSES for event in events))
        self.assertTrue(
            all(
                event.affected_agents
                and set(event.affected_agents) <= EVENT_AGENTS
                for event in events
            )
        )

    def test_new_scheduled_event_is_materialized_once_and_used_as_story_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            with service._lock:
                from open_shift.store import WorldStore

                with WorldStore(service.db_path) as store:
                    store.set_meta("current_story_day", "3")
                    service._ensure_scheduled_public_event(store)
                    service._ensure_scheduled_public_event(store)
                    records = store.list_events()
                    source_events = service._daily_source_events(records, 3)
            feed = service.tablet_feed({"limit": 8})
            self.assertEqual(feed["world_day"], 3)
            self.assertEqual(
                [item["event_key"] for item in feed["items"]],
                [select_scheduled_public_event(3, 7).event_key],
            )
            self.assertEqual(
                [
                    event["payload"]["event_key"]
                    for event in source_events
                    if event["event_type"] == "public_world_event"
                ],
                [select_scheduled_public_event(3, 7).event_key],
            )

    def test_first_day_uses_code_owned_fixed_tablet_articles(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            feed = service.tablet_feed({"limit": 8})
            self.assertEqual(len(feed["items"]), 3)
            self.assertEqual(
                {item["event_key"] for item in feed["items"]},
                {
                    "city_news_day_1_transit",
                    "city_news_day_1_night_market",
                    "city_news_day_1_weather",
                },
            )

    def test_public_event_is_used_as_a_daily_graph_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=0,
            )
            service.publish_public_world_event(self._event())
            graph = service.prepare_daily_story_graph(1)
            arrival_topics = [
                node.topic for node in graph.nodes if node.kind.value == "arrival_order"
            ]
            self.assertTrue(any("客户资料" in topic for topic in arrival_topics))

    def test_character_story_catalogue_has_distinct_multi_day_arcs(self) -> None:
        self.assertGreaterEqual(len(CHARACTER_STORY_ARCS), 6)
        self.assertGreaterEqual(
            {arc.owner_id for arc in CHARACTER_STORY_ARCS},
            {"alma", "sei", "stella", "dorothy", "dana"},
        )
        self.assertTrue(all(len(arc.stages) >= 2 for arc in CHARACTER_STORY_ARCS))
        day_one = character_story_arcs_for_day(1)
        self.assertEqual(len(day_one), len(CHARACTER_STORY_ARCS))
        self.assertEqual(len({arc.owner_id for arc, _ in day_one}), 5)

    def test_character_story_stage_is_safe_for_dialogue(self) -> None:
        arc, stage = character_story_arcs_for_day(1)[0]
        payload = __import__("open_shift.world_events", fromlist=["character_story_event"]).character_story_event(arc, stage)
        self.assertEqual(payload["event_key"], "alma_client_file_day_1")
        self.assertNotIn("story_arc_started", repr(payload))
        self.assertIn("facts", payload)

    def test_city_event_chain_materializes_three_days_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "world.sqlite3"
            service = WorldSceneService(path, advance_minutes=0)
            with WorldStore(path) as store:
                service._ensure_city_event_chain(store, 2)
                service._ensure_city_event_chain(store, 2)
                first = [event for event in store.list_events() if event["event_type"] == "city_event_chain_stage"]
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["payload"]["lifecycle"], "rumor")
                service._ensure_city_event_chain(store, 4)
                second = [event for event in store.list_events() if event["event_type"] == "city_event_chain_stage"]
                self.assertEqual(len(second), 3)
                self.assertEqual([event["payload"]["lifecycle"] for event in second], ["rumor", "developing", "concluded"])
                self.assertEqual(len(CITY_EVENT_CHAINS), 3)
                store.set_meta("current_story_day", 4)

            feed = service.tablet_feed({"limit": 8})
            self.assertEqual(len(feed["items"]), 3)
            self.assertEqual(feed["items"][0]["lifecycle"], "concluded")

    def test_tablet_feed_deduplicates_event_keys_and_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(Path(temp_dir) / "world.sqlite3", advance_minutes=0)
            event = self._event()
            with service._lock:
                from open_shift.store import WorldStore

                with WorldStore(service.db_path) as store, store.transaction():
                    store.append_event(0, "public_world_event", "alma", payload=event.to_dict())
                    duplicate_key = event.to_dict()
                    duplicate_key["summary"] = "同一事件的重复更新。"
                    store.append_event(1, "public_world_event", "alma", payload=duplicate_key)
                    duplicate_content = event.to_dict()
                    duplicate_content["event_key"] = "duplicate_content_key"
                    store.append_event(2, "public_world_event", "alma", payload=duplicate_content)
            feed = service.tablet_feed({"limit": 3})
            self.assertEqual(len(feed["items"]), 2)
            self.assertEqual(feed["items"][0]["summary"], event.summary)
            self.assertEqual(feed["items"][1]["summary"], "同一事件的重复更新。")

    def test_story_prepare_waits_for_a_ready_graph(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=0,
            )
            result = service.prepare_story_day({"request_id": "prepare-1"})
            self.assertEqual(result["world_day"], 1)
            self.assertEqual(result["status"], "ready")
            self.assertFalse(result["opening_seen"])
            self.assertEqual(result["shift_phase"], "playing")
            self.assertEqual(result["last_completed_story_day"], 0)
            replay = service.prepare_story_day({"request_id": "prepare-2"})
            self.assertEqual(replay, result)

    def test_story_prepare_does_not_call_dialogue_provider(self) -> None:
        class CountingProvider(MockProvider):
            dialogue_calls = 0
            player_calls = 0

            @classmethod
            def generate_dialogue_line(cls, context):
                cls.dialogue_calls += 1
                return super().generate_dialogue_line(context)

            @classmethod
            def generate_player_dialogue_line(cls, context):
                cls.player_calls += 1
                return super().generate_player_dialogue_line(context)

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                provider_factory=CountingProvider,
                advance_minutes=0,
                daily_story_mode=True,
            )
            service.prepare_story_day({"request_id": "skeleton-only"})
            self.assertEqual(CountingProvider.dialogue_calls, 0)
            self.assertEqual(CountingProvider.player_calls, 0)

    def test_prepare_story_day_does_not_wait_for_next_day_provider(self) -> None:
        class BlockingProvider(MockProvider):
            started = False
            calls = 0

            def generate_world_event_candidates(self, day, context):
                type(self).started = True
                type(self).calls += 1
                # Keep the provider deliberately slower than the assertion
                # threshold so a loaded CI worker cannot make this test
                # flaky while still proving prepare_story_day is non-blocking.
                time.sleep(0.75)
                return (
                    PublicWorldEvent(
                        "prefetched_transit_day_2",
                        "city",
                        "developing",
                        "下一天的交通安排有变化",
                        "施工让常用线路需要绕行。",
                        ("alma", "stella"),
                    ),
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                provider_factory=BlockingProvider,
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=1,
            )
            started = time.monotonic()
            result = service.prepare_story_day({"request_id": "prefetch-open"})
            elapsed = time.monotonic() - started
            self.assertEqual(result["status"], "ready")
            self.assertLess(elapsed, 0.5)
            service.wait_for_background_generation(5)
            with WorldStore(service.db_path) as store:
                self.assertEqual(BlockingProvider.calls, 1)
                self.assertIsNotNone(
                    store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)
                )
                self.assertIsNotNone(
                    store.get_meta("llm_public_event_selection:2")
                )

    def test_foreground_can_take_over_while_prefetch_is_waiting(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class SlowProvider(MockProvider):
            def generate_world_event_candidates(self, day, context):
                started.set()
                release.wait(5)
                return (WorldEventTests._event(),)

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3", provider_factory=SlowProvider,
                daily_story_mode=True, prefetch_days=1,
            )
            service.prepare_story_day({})
            try:
                self.assertTrue(started.wait(2))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    try:
                        opening = executor.submit(service.open_scene, {"request_id": "today"})
                        self.assertEqual(opening.result(timeout=2).scene_id, "opening_day_1")
                        tomorrow = executor.submit(service.prepare_daily_story_skeleton, 2)
                        graph = tomorrow.result(timeout=2)
                    finally:
                        release.set()
            finally:
                release.set()
                service.wait_for_background_generation(5)
            with WorldStore(service.db_path) as store:
                self.assertIsNone(store.get_meta("llm_public_event_selection:2"))
                self.assertIsNotNone(store.get_meta("scheduled_public_event_selection:2"))
                record = store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)
                self.assertEqual(record["graph"], graph.to_dict())
                receipt = json.loads(store.get_meta("background_generation:2"))
                self.assertIn(receipt["status"], {"ready", "fallback"})

    def test_prefetch_provider_failure_uses_local_event_and_is_idempotent(self) -> None:
        class FailingProvider(MockProvider):
            calls = 0

            def generate_world_event_candidates(self, day, context):
                type(self).calls += 1
                raise RuntimeError("synthetic prefetch failure")

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                provider_factory=FailingProvider,
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=1,
            )
            service.prepare_story_day({"request_id": "prefetch-fallback-1"})
            service.wait_for_background_generation(5)
            service.prepare_story_day({"request_id": "prefetch-fallback-2"})
            service.wait_for_background_generation(1)
            with WorldStore(service.db_path) as store:
                self.assertEqual(FailingProvider.calls, 1)
                attempt = json.loads(
                    store.get_meta("llm_public_event_attempt:2") or "{}"
                )
                self.assertEqual(attempt.get("status"), "fallback")
                background = json.loads(
                    store.get_meta("background_generation:2") or "{}"
                )
                self.assertEqual(background.get("status"), "fallback")
                graph = store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)
                self.assertIsNotNone(graph)

    def test_prefetch_timeout_is_persisted_and_does_not_block_later_completion(self) -> None:
        class BlockingProvider(MockProvider):
            started = threading.Event()
            release = threading.Event()

            def generate_world_event_candidates(self, day, context):
                type(self).started.set()
                type(self).release.wait(5)
                return (
                    PublicWorldEvent(
                        "prefetched_timeout_day_2",
                        "city",
                        "developing",
                        "延迟生成的交通事件",
                        "后台任务稍后完成。",
                        ("alma", "stella"),
                    ),
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                provider_factory=BlockingProvider,
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=1,
            )
            service.prepare_story_day({"request_id": "prefetch-timeout"})
            self.assertTrue(BlockingProvider.started.wait(2))
            service.wait_for_background_generation(0.01)
            with WorldStore(service.db_path) as store:
                timed_out = json.loads(
                    store.get_meta("background_generation:2") or "{}"
                )
            self.assertEqual(timed_out.get("status"), "timeout")
            self.assertEqual(timed_out.get("timeout_seconds"), 0.01)

            BlockingProvider.release.set()
            service.wait_for_background_generation(5)
            with WorldStore(service.db_path) as store:
                completed = json.loads(
                    store.get_meta("background_generation:2") or "{}"
                )
                self.assertIn(completed.get("status"), {"ready", "fallback"})
                self.assertTrue(completed.get("timeout_observed"))
                self.assertIsNotNone(
                    store.get_daily_story_graph(2, DAILY_STORY_GRAPH_VERSION)
                )

    def test_three_consecutive_story_days_materialize_and_replay_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = WorldSceneService(
                Path(temp_dir) / "world.sqlite3",
                provider_factory=MockProvider,
                advance_minutes=0,
                daily_story_mode=True,
                prefetch_days=0,
            )
            graphs = [service.prepare_daily_story_graph(day) for day in (1, 2, 3)]
            replayed = [service.prepare_daily_story_graph(day) for day in (1, 2, 3)]
            self.assertEqual(replayed, graphs)
            with WorldStore(service.db_path) as store:
                records = store.list_daily_story_graphs()
                self.assertEqual(
                    [(item["day_index"], item["status"]) for item in records],
                    [(1, "ready"), (2, "ready"), (3, "ready")],
                )
                source_ids = [
                    tuple(item["source_event_ids"])
                    for item in records
                ]
                self.assertEqual(len({ids for ids in source_ids}), 3)
                self.assertEqual(
                    len(
                        [
                            event
                            for event in store.list_events()
                            if event["event_type"] == "public_world_event"
                        ]
                    ),
                    5,
                )


if __name__ == "__main__":
    unittest.main()
