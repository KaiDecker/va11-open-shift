"""Atomic drink receipts shared by daily stories and standalone scenes."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Mapping

from . import local_dialogue, off_duty, scene_history, story_sources
from .bridge import BridgeError, OrderResolution, ScenePackage
from .drinks import (
    DrinkOrder, DrinkSubmission, ServiceResult, VisitPreference, daily_order_for_customer,
    evaluate_service, service_income,
)
from .scene_dialogue import SceneDialogue
from .store import WorldStore
from .story_graph import DailyStoryGraph, StoryGraphNode, StoryNodeKind


@dataclass(frozen=True, slots=True)
class ServedOrder:
    order: DrinkOrder
    event_id: int
    resolution: OrderResolution
    topic: str | None
    replay: bool
    resolution_input: str
    shift_phase: str
    exchange: off_duty.Exchange | None = None


@dataclass(frozen=True, slots=True)
class _DailyOrder:
    graph: DailyStoryGraph
    arrival: StoryGraphNode

    def advance(self, store: WorldStore, order_id: str, served: int, target: StoryGraphNode, income: int) -> None:
        if target.scene is None or target.service_category is None:
            raise ValueError("selected daily result branch was invalid")
        day, version = self.graph.day_index, self.graph.generation_version
        store.record_story_branch_commit(
            day_index=day, generation_version=version, order_id=order_id,
            arrival_node_id=self.arrival.node_id, result_node_id=target.node_id,
            category=target.service_category.value, service_event_id=served, income_delta=income,
        )
        store.advance_daily_story_cursor(day, version, self.arrival.node_id, target.node_id)
        store.set_meta("player_shift_income", int(store.get_meta("player_shift_income", "0") or 0) + income)
        store.set_meta_record(f"story_scene_node:{target.scene.scene_id}", day_index=day, node_id=target.node_id)


def visit_order(
    store: WorldStore, graph: DailyStoryGraph, arrival: StoryGraphNode,
) -> tuple[DrinkOrder, str]:
    """Decide only when a guest arrives. Tomorrow's graph can predate tonight's last drink."""
    if arrival.scene is None or arrival.scene.order is None:
        raise ValueError("arrival has no order")
    draft = arrival.scene.order
    through = min(graph.day_index - 1, int(store.get_meta("last_completed_story_day", "0") or 0))
    if through < 1:
        return draft, ""

    # Reserve unmet requests first. Never change a cup already served this shift.
    used = set(store.served_orders(graph.day_index).values())
    ids = graph.arrival_ids
    remaining = [graph.node(key) for key in ids[ids.index(arrival.node_id):]]
    candidates = []
    for node in remaining:
        assert node.customer_id is not None
        recent = store.recent_services(node.customer_id, through)
        candidates.append((node, VisitPreference.from_services(recent)))
    candidates.sort(key=lambda item: item[1].retry, reverse=True)
    for node, preference in candidates:
        assert node.customer_id is not None
        choice = daily_order_for_customer(
            node.customer_id, graph.source_event_id(node), graph.day_index, used, preference,
        )
        if node.node_id == arrival.node_id:
            order = draft if choice.requested_drink_id == draft.requested_drink_id else replace(
                choice, order_id=draft.order_id,
            )
            return order, preference.reminder(order)
        used.add(choice.preference_tags[0])
    raise ValueError("arrival is missing from its shift")


def _daily_order(store: WorldStore, scene_id: str, order_id: str, version: str) -> _DailyOrder | None:
    reference = scene_history.story_node(store, scene_id, version)
    if reference is None:
        return None
    graph, arrival = reference
    day, node_id = graph.day_index, arrival.node_id
    if arrival.kind is not StoryNodeKind.ARRIVAL_ORDER:
        raise ValueError("story order did not reference an arrival node")
    progress = store.get_daily_story_progress(day, version)
    if progress is None or (
        progress["current_node_id"] != node_id and store.get_story_branch_commit(order_id) is None
    ):
        raise BridgeError(409, "story_branch_already_advanced", "the daily story had already advanced past this order")
    return _DailyOrder(graph, arrival)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _save_receipt(store: WorldStore, served: ServedOrder, record: dict[str, Any]) -> None:
    scene_history.record_scene(
        store, f"bridge_order:{served.order.order_id}", record, served.resolution.scene, served.event_id,
    )


def commit_order(
    store: WorldStore, request: Mapping[str, Any], version: str, dialogue: SceneDialogue,
) -> ServedOrder:
    """Validate, charge and issue a playable response in the caller's transaction."""
    scene_id, order_id = str(request["scene_id"]), str(request["order_id"])
    if not isinstance(request["drink"], Mapping):
        raise ValueError("drink must be an object")
    submission = DrinkSubmission.from_dict(request["drink"])
    drink = submission.to_dict()
    issued, source = scene_history.issued_scene(store, scene_id)
    order = issued.order
    if source is None or order is None or order.order_id != order_id:
        raise KeyError("order_id did not belong to the scene")
    if store.get_meta(f"bridge_ack:{scene_id}") is None:
        raise BridgeError(409, "scene_not_acknowledged", "the order scene must be acknowledged before serving a drink")
    daily = _daily_order(store, scene_id, order_id, version)
    topic = daily.arrival.topic if daily else None
    phase = daily.graph.shift_phase(daily.arrival) if daily else "first_half"
    scene_history.record_request(store, "order", request)
    resolution_input = _json({"scene_id": scene_id, "order_id": order_id, "drink": drink})
    receipt = store.get_meta(f"bridge_order:{order_id}")
    if receipt is not None:
        record = json.loads(receipt)
        if record.get("resolution_input") != resolution_input:
            raise BridgeError(409, "order_already_resolved", "the order was already resolved with a different drink")
        result = ServiceResult.from_dict(record["result"])
        event_id = int(record["service_event_id"])
        if record.get("scene") is not None:
            scene = ScenePackage.from_dict(record["scene"])
            outcome = OrderResolution(result, scene, int(record.get("income_delta", 0)))
            return ServedOrder(
                order, event_id, outcome, topic, replay=True, resolution_input=resolution_input, shift_phase=phase,
            )
        # Older standalone saves can have a committed drink but no response.
        if daily:
            raise ValueError("daily order receipt was missing its scene")
        income, response_id = 0, None
    else:
        result = evaluate_service(order, submission)
        income = service_income(result, submission) if daily else 0
        event = {
            "source_scene_id": scene_id, "source_event_id": source["event_id"], "order": order.to_dict(),
            "drink": drink, "result": result.to_dict(),
        }
        response_id = None
        if daily:
            target = daily.graph.node(dict(daily.arrival.branch_targets)[result.category.value])
            if target.scene is None or target.service_category != result.category:
                raise ValueError("selected daily result branch was invalid")
            response_id = target.scene.scene_id
            source = story_sources.visit_event(store, daily.graph.day_index, source)
            slot = local_dialogue.tasting_variant(store, daily.graph.day_index, result)
            if slot is not None:
                source["tasting_variant"] = slot
            event.update(off_duty.choices(source))
            event.update(
                source_event_id=daily.graph.source_event_id(daily.arrival),
                story_day=daily.graph.day_index, story_node_id=target.node_id, income_delta=income,
            )
        event_id = store.append_event(store.current_tick, "drink_served", order.customer_id, payload=event)
        record = {"resolution_input": resolution_input, "service_event_id": event_id, "result": result.to_dict()}
        if daily:
            daily.advance(store, order_id, event_id, target, income)
            record["income_delta"] = income

    # Older local arrivals used the day rotation even when a life event was recorded.
    exchange = None if issued.lines[0].line_id == "local_order_1" else off_duty.for_event(source)
    fallback = dialogue.feedback(order, result, event_id, response_id, topic, exchange=exchange)
    served = ServedOrder(
        order, event_id, OrderResolution(result, fallback, income), topic,
        replay=False, resolution_input=resolution_input, shift_phase=phase, exchange=exchange,
    )
    _save_receipt(store, served, record)
    return served


def publish_reaction(store: WorldStore, served: ServedOrder, scene: ScenePackage) -> OrderResolution:
    """Only replace dialogue for the exact event that started generation."""
    record = json.loads(store.get_meta(f"bridge_order:{served.order.order_id}") or "{}")
    if (
        record.get("resolution_input") != served.resolution_input
        or record.get("service_event_id") != served.event_id
        or scene.scene_id != served.resolution.scene.scene_id
    ):
        raise BridgeError(409, "order_already_resolved", "the order resolution changed while generating dialogue")
    if store.get_meta(f"bridge_ack:{scene.scene_id}") is not None:
        # A retry may have already displayed and acknowledged the local response.
        return served.resolution
    outcome = replace(served.resolution, scene=scene)
    _save_receipt(store, replace(served, resolution=outcome), record)
    return outcome
