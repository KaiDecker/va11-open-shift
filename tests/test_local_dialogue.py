from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from open_shift import local_dialogue, off_duty, recollections, scene_dialogue
from open_shift.drinks import AlcoholRequirement, ServiceCategory, ServiceResult, order_for_customer
from open_shift.store import ServedVisit, WorldStore


class LocalDialogueTests(unittest.TestCase):
    def test_openings_vary_but_replay_with_the_same_speakers(self) -> None:
        openings = [local_dialogue.opening(day) for day in range(1, 21)]
        self.assertEqual(len({s.lines[0].text for s in openings}), 20)
        for day, scene in enumerate(openings, 1):
            self.assertEqual(scene, local_dialogue.opening(day))
            self.assertEqual([line.speaker_id for line in scene.lines], ["dana", "jill"] * 2)
            self.assertIsNone(scene.lines[1].portrait_id)

    def test_tasting_rotates_with_served_drinks_even_on_the_same_calendar_slot(self) -> None:
        store = Mock(spec=WorldStore)
        history = []
        store.recent_visit_sources.return_value = history
        result = ServiceResult("order", "sei", ServiceCategory.EXACT, "scloud", "Sun Cloud", True)
        for day in (1, 4, 7):
            slot = local_dialogue.tasting_variant(store, day, result)
            history.append(ServedVisit(day, "sei", "rested", 0, "scene", "exact", "scloud", slot, None))
        self.assertEqual([v.tasting for v in history], [0, 1, 2])
        history.append(history[0]._replace(day=8, guest="alma"))
        self.assertEqual(local_dialogue.tasting_variant(store, 10, result), 0)
        self.assertIsNone(local_dialogue.tasting_variant(store, 10, replace(result, category=ServiceCategory.WRONG)))

    def test_taste_comparison_uses_the_previous_served_flavor_and_respects_a_miss(self) -> None:
        store = Mock(spec=WorldStore)
        result = ServiceResult("day_9_local", "sei", ServiceCategory.EXACT, "scloud", "Sun Cloud", True)
        visits = [ServedVisit(5 + i, "sei", "worked", i, "", "exact", "moblast", i, None) for i in range(3)]
        store.recent_visit_sources.return_value = visits
        flavor = local_dialogue.tasting_variant(store, 9, result)
        self.assertEqual(flavor, "sweet")
        order = replace(order_for_customer("sei", 1), order_id=result.order_id)
        event = {"event_type": "worked", "actor_id": "sei", "tasting_variant": flavor}
        text = local_dialogue.reaction(order, result, 1, None, exchange=off_duty.for_event(event)).lines[0].text
        self.assertRegex(text, "甜的.*苦的.*Sun Cloud")
        for change in (dict(category="wrong"), dict(drink="scloud"), dict(tasting=flavor)):
            visits.append(visits[-1]._replace(day=8, **change))
            slot = local_dialogue.tasting_variant(store, 9, result)
            self.assertEqual(slot, "handoff")
            visits.pop()

        visits.append(visits[-1]._replace(day=8, tasting="handoff", drink="scloud"))
        self.assertIsInstance(local_dialogue.tasting_variant(store, 9, result), int)
        short = off_duty.for_event(event | {"tasting_variant": "handoff"})
        scene = local_dialogue.reaction(order, result, 1, None, exchange=short)
        self.assertEqual([line.speaker_id for line in scene.lines], ["jill", "sei"])
        self.assertEqual(scene.lines[0].text, "Sun Cloud。" + short.follow_up)
        self.assertEqual(scene.lines[1].line_id, "departure")
        self.assertEqual(scene.lines[1].text, short.goodbye)
        for category in (ServiceCategory.WRONG, ServiceCategory.SPECIAL, ServiceCategory.ACCEPTABLE):
            actual = local_dialogue.reaction(order, replace(result, category=category), 1, None, exchange=short)
            self.assertEqual(len(actual.lines), 3)

    def test_opening_uses_actual_sales_and_keeps_each_setup_before_its_payoff(self) -> None:
        store = Mock(spec=WorldStore)
        visit = ServedVisit(30, "sei", "worked", 0, "order", "exact", "scloud", 1, None)
        store.recent_visit_sources.return_value = [
            visit, visit._replace(day=29), visit._replace(drink="beer", category="acceptable"),
            visit._replace(drink="beer", category="wrong"),
        ]
        lines = local_dialogue.opening(31, store).lines
        self.assertIn("Sun Cloud", lines[0].text)
        self.assertIn("2 杯", lines[0].text)
        self.assertIn("Beer", lines[1].text)
        self.assertIn("1 杯", lines[2].text)
        prior = set()
        for day in range(1, 366):
            item = local_dialogue._opening_lines(day, store)
            if item in local_dialogue._OPENINGS[7:14]:
                index = local_dialogue._OPENINGS.index(item) - 7
                prior.remove(local_dialogue._OPENINGS[index])
            prior.add(item)

    def test_same_taste_gets_different_conversations_and_a_stable_order_card(self) -> None:
        for customer in ("alma", "sei", "dorothy", "stella", "dana"):
            with self.subTest(customer=customer):
                base = order_for_customer(customer, 1)
                cards, setups, replies, closings = set(), set(), set(), set()
                for day in range(1, 6):
                    prefix = f"day_{day}_customer_1"
                    arrival = local_dialogue.arrival(base, prefix + "_order")
                    order = arrival.order
                    cards.add(order.display_text)
                    setups.add(arrival.lines[0].text)
                    replies.add(arrival.lines[1].text)
                    self.assertTrue(arrival.lines[0].text.endswith(order.display_text))
                    self.assertEqual(order.preference_tags, base.preference_tags[:1])
                    result = ServiceResult(base.order_id, customer, ServiceCategory.ACCEPTABLE,
                                           "beer", "Beer", True)
                    scene = local_dialogue.reaction(order, result, 1, prefix + "_acceptable")
                    self.assertIn("Beer", scene.lines[0].text)
                    self.assertEqual(scene.lines[-1].line_id, "departure")
                    closings.add(scene.lines[-1].text)
                    self.assertEqual(scene, local_dialogue.reaction(order, result, 99, scene.scene_id))
                self.assertEqual(len(cards), 1)
                self.assertEqual([len(group) for group in (setups, replies, closings)], [5, 5, 5])

    def test_every_action_keeps_the_order_card_and_finishes_its_own_conversation(self) -> None:
        dialogue = scene_dialogue.SceneDialogue("local", self.fail)
        for kind, variants in off_duty.TOPICS.items():
            for index, voices in enumerate(variants):
                for field in ("aside", "reply", "follow_up", "goodbye"):
                    self.assertEqual(len({getattr(v, field) for v in voices.values()}), 4, (kind, index, field))
                for guest, expected in voices.items():
                    with self.subTest(kind=kind, guest=guest, variant=index):
                        event = {"event_id": 12, "actor_id": guest, "event_type": kind,
                                 "dialogue_variant": index, "payload": {"summary": "private"}}
                        base = order_for_customer(guest, 12)
                        scene = dialogue.arrival(event, {}, 0, None, order=base, reminder="上次没喝成。")
                        self.assertEqual(scene.order, local_dialogue.arrival(base, None).order)
                        self.assertEqual(scene.lines[0].text, expected.aside + "上次没喝成。" + scene.order.display_text)
                        self.assertEqual(scene.lines[1].text, expected.reply)
                        result = ServiceResult(base.order_id, guest, ServiceCategory.ACCEPTABLE, "beer", "Beer", True)
                        feedback = dialogue.feedback(scene.order, result, 33, None, None, exchange=off_duty.for_event(event))
                        self.assertEqual([line.text for line in feedback.lines[1:]], [expected.follow_up, expected.goodbye])
                        self.assertEqual(feedback.lines[-1].line_id, "departure")
                        self.assertNotIn("private", repr(scene))

    def test_each_guest_keeps_their_voice_for_every_service_result(self) -> None:
        for category in ServiceCategory:
            reactions = []
            for guest in ("alma", "sei", "dorothy", "stella", "dana"):
                order = local_dialogue.arrival(order_for_customer(guest, 1), None).order
                result = ServiceResult(order.order_id, guest, category, "beer", "Beer", True)
                scene = local_dialogue.reaction(order, result, 1, "day_5_customer_1_result")
                self.assertEqual([line.speaker_id for line in scene.lines], [guest, "jill", guest])
                self.assertEqual(scene.lines[-1].line_id, "departure")
                if category is ServiceCategory.WRONG:
                    self.assertIn("不收钱", scene.lines[1].text)
                    reactions.append(scene.lines[-1].text)
                else:
                    self.assertIn("Beer", scene.lines[0].text)
                    reactions.append(scene.lines[0].text)
            self.assertEqual(len(set(reactions)), len(reactions), category)

    def test_recall_cues_still_match_their_guests_own_scripts(self) -> None:
        for guest, entries in recollections._RECALLS.items():
            for item in entries:
                with self.subTest(guest=guest, cue=item.cue):
                    if item.previous == "character_story_stage":
                        scripts = [scene for arc, stages in off_duty._STORIES.items()
                                   if arc.startswith(guest + "_") for scene in stages]
                    else:
                        scripts = [group[guest] for group in off_duty.TOPICS[item.previous]]
                    self.assertTrue(any(item.cue in scene.aside for scene in scripts))
                    self.assertTrue(set(item.today) <= off_duty.TOPICS.keys())

    def test_previous_recall_cannot_seed_itself_or_reuse_older_material(self) -> None:
        with tempfile.TemporaryDirectory() as root, WorldStore(Path(root) / "world.db") as store:
            visits = []

            def visit(day, kind, text, *, recall=False):
                scene = f"day_{day}_customer_1_order"
                visits.append((day, kind, scene))
                lines = [{"speaker_id": "sei", "line_id": "visit_order_1", "text": text}]
                if recall:
                    lines.append({"speaker_id": "sei", "line_id": "recall_guest", "text": "看不见门"})
                store.set_meta_record("dialogue_transcript:" + scene, story_day=day, scene_id=scene, lines=lines)

            visit(5, "travelled", "路上哼的曲子")
            visit(7, "worked", "下班后还在排班", recall=True)
            self.assertIsNone(recollections.for_visit(store, 9, "sei", "rested", visits))
            # The visit on day 7 can supply a new fact, the day 5 material was already used.
            self.assertEqual(recollections.for_visit(store, 10, "sei", "rested", visits).cue, "排班")
            visit(10, "worked", "今天下班了", recall=True)
            self.assertIsNone(recollections.for_visit(store, 13, "sei", "rested", visits))

    def test_existing_orders_do_not_invent_a_conversation_after_an_upgrade(self) -> None:
        order = order_for_customer("alma", 1)
        result = ServiceResult(order.order_id, "alma", ServiceCategory.EXACT,
                               order.requested_drink_id, order.requested_name, True)
        scene = local_dialogue.reaction(order, result, 1, "day_3_customer_1_exact")
        self.assertNotIn("画像", scene.lines[-1].text)
        new = local_dialogue.arrival(order, "day_3_customer_1_order")
        self.assertIn("支笔", new.lines[0].text)
        reaction = local_dialogue.reaction(new.order, result, 2, "day_3_customer_1_exact")
        self.assertIn("画像", reaction.lines[-1].text)

    def test_wrong_drinks_keep_specific_feedback_and_no_success_callback(self) -> None:
        base = replace(order_for_customer("sei", 1), alcohol_requirement=AlcoholRequirement.FORBIDDEN)
        order = local_dialogue.arrival(base, "day_2_customer_1_order").order
        self.assertIn("别加酒精", order.display_text)
        wrong = ServiceResult(order.order_id, "sei", ServiceCategory.WRONG, "beer", "Beer", True)
        scene = local_dialogue.reaction(order, wrong, 1, "day_2_customer_1_wrong")
        self.assertIn("有酒精", scene.lines[0].text)
        self.assertIn("不收钱", scene.lines[1].text)
        self.assertNotIn("花店", scene.lines[-1].text)
