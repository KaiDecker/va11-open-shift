"""Atomic drink receipts shared by daily stories and standalone scenes."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any, Mapping

from .bridge import BridgeError, OrderResolution, ScenePackage
from .drinks import DrinkOrder, DrinkSubmission, ServiceResult, evaluate_service, service_income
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
        store.set_meta(f"story_scene_node:{target.scene.scene_id}", _json({
            "day_index": day, "node_id": target.node_id,
        }))


def _daily_order(store: WorldStore, scene_id: str, order_id: str, version: str) -> _DailyOrder | None:
    raw = store.get_meta(f"story_scene_node:{scene_id}")
    if raw is None:
        return None
    reference = json.loads(raw)
    if not isinstance(reference, dict):
        raise ValueError("story scene reference was invalid")
    day, node_id = int(reference["day_index"]), str(reference["node_id"])
    record = store.get_daily_story_graph(day, version)
    if record is None or not isinstance(record["graph"], Mapping):
        raise ValueError("daily story graph was unavailable during order resolution")
    graph = DailyStoryGraph.from_dict(record["graph"])
    arrival = graph.node(node_id)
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
    scene = served.resolution.scene
    record["scene"] = scene.to_dict()
    store.set_meta(f"bridge_order:{served.order.order_id}", _json(record))
    store.set_meta(f"bridge_scene:{scene.scene_id}", served.event_id)
    store.set_meta(f"bridge_scene_payload:{scene.scene_id}", _json(record["scene"]))


def commit_order(
    store: WorldStore, request: Mapping[str, Any], version: str, dialogue: SceneDialogue,
) -> ServedOrder:
    """Validate, charge and issue a playable response in the caller's transaction."""
    scene_id, order_id = str(request["scene_id"]), str(request["order_id"])
    if not isinstance(request["drink"], Mapping):
        raise ValueError("drink must be an object")
    submission = DrinkSubmission.from_dict(request["drink"])
    drink = submission.to_dict()
    try:
        source_id = int(store.get_meta(f"bridge_scene:{scene_id}") or "")
    except ValueError:
        raise KeyError("scene_id was not issued by the bridge") from None
    payload = store.get_meta(f"bridge_scene_payload:{scene_id}")
    if payload is None:
        raise KeyError("scene payload was not issued by the bridge")
    order = ScenePackage.from_dict(json.loads(payload)).order
    if order is None or order.order_id != order_id:
        raise KeyError("order_id did not belong to the scene")
    if store.get_meta(f"bridge_ack:{scene_id}") is None:
        raise BridgeError(409, "scene_not_acknowledged", "the order scene must be acknowledged before serving a drink")
    daily = _daily_order(store, scene_id, order_id, version)
    topic = daily.arrival.topic if daily else None
    request_key = f"bridge_order_request:{request['request_id']}"
    # Match existing receipts, including escaped non-ASCII request data.
    request_json = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    resolution_input = _json({"scene_id": scene_id, "order_id": order_id, "drink": drink})
    prior = store.get_meta(request_key)
    if prior is not None and prior != request_json:
        raise BridgeError(409, "request_id_conflict", "request_id was already used with different content")
    store.set_meta(request_key, request_json)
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
            return ServedOrder(order, event_id, outcome, topic, replay=True, resolution_input=resolution_input)
        # Older standalone saves can have a committed drink but no response.
        if daily:
            raise ValueError("daily order receipt was missing its scene")
        income, response_id = 0, None
    else:
        result = evaluate_service(order, submission)
        income = service_income(result, submission) if daily else 0
        event = {
            "source_scene_id": scene_id, "source_event_id": source_id, "order": order.to_dict(),
            "drink": drink, "result": result.to_dict(),
        }
        response_id = None
        if daily:
            target = daily.graph.node(dict(daily.arrival.branch_targets)[result.category.value])
            if target.scene is None or target.service_category != result.category:
                raise ValueError("selected daily result branch was invalid")
            response_id = target.scene.scene_id
            event.update(
                source_event_id=daily.graph.source_event_id(daily.arrival),
                story_day=daily.graph.day_index, story_node_id=target.node_id, income_delta=income,
            )
        event_id = store.append_event(store.current_tick, "drink_served", order.customer_id, payload=event)
        record = {"resolution_input": resolution_input, "service_event_id": event_id, "result": result.to_dict()}
        if daily:
            daily.advance(store, order_id, event_id, target, income)
            record["income_delta"] = income

    fallback = dialogue.feedback(order, result, event_id, response_id, topic)
    served = ServedOrder(
        order, event_id, OrderResolution(result, fallback, income), topic,
        replay=False, resolution_input=resolution_input,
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
    outcome = replace(served.resolution, scene=scene)
    _save_receipt(store, replace(served, resolution=outcome), record)
    return outcome
