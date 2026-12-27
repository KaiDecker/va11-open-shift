from __future__ import annotations

import unittest
from dataclasses import replace

from open_shift import local_dialogue, off_duty, scene_dialogue
from open_shift.drinks import AlcoholRequirement, ServiceCategory, ServiceResult, order_for_customer


class LocalDialogueTests(unittest.TestCase):
    def test_openings_vary_but_replay_with_the_same_speakers(self) -> None:
        openings = [local_dialogue.opening(day) for day in range(1, 21)]
        self.assertEqual(len({s.lines[0].text for s in openings}), 20)
        for day, scene in enumerate(openings, 1):
            self.assertEqual(scene, local_dialogue.opening(day))
            self.assertEqual([line.speaker_id for line in scene.lines], ["dana", "jill"] * 2)
            self.assertIsNone(scene.lines[1].portrait_id)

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
                    self.assertTrue(scene.lines[-1].text.startswith("我先走了"))
                    closings.add(scene.lines[-1].text)
                    self.assertEqual(scene, local_dialogue.reaction(order, result, 99, scene.scene_id))
                self.assertEqual(len(cards), 1)
                self.assertEqual([len(group) for group in (setups, replies, closings)], [5, 5, 5])

    def test_every_action_keeps_the_order_card_and_finishes_its_own_conversation(self) -> None:
        dialogue = scene_dialogue.SceneDialogue("local", self.fail)
        for kind, variants in off_duty.TOPICS.items():
            for index, voices in enumerate(variants):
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
                        self.assertTrue(expected.goodbye.startswith("我先走了"))
                        self.assertNotIn("private", repr(scene))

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
