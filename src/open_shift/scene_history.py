"""Shared scene receipts, displayed transcripts and participant-specific memories."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from . import narrative
from .bridge import BridgeError, ScenePackage
from .store import WorldStore
from .story_graph import DailyStoryGraph, StoryGraphNode


def record_scene(
    store: WorldStore, key: str, record: dict[str, Any], scene: ScenePackage, source: int | str,
) -> None:
    """Publish the same replayable scene for opens, order results and late reactions."""
    payload = scene.to_dict()
    store.set_meta_record(key, **(record | {"scene": payload}))
    store.set_meta(f"bridge_scene:{scene.scene_id}", source)
    store.set_meta_record(f"bridge_scene_payload:{scene.scene_id}", **payload)


def issued_scene(store: WorldStore, scene_id: str) -> tuple[ScenePackage, dict[str, Any] | None]:
    issued = store.get_meta(f"bridge_scene:{scene_id}")
    source = None
    if issued != "ambient":
        try:
            source = store.get_event(int(issued or ""))
        except ValueError:
            raise KeyError("scene_id was not issued by the bridge") from None
        if source is None:
            raise KeyError("scene_id was not issued by the bridge")
    payload = store.get_meta(f"bridge_scene_payload:{scene_id}")
    if payload is None:
        raise KeyError("scene payload was not issued by the bridge")
    scene = ScenePackage.from_dict(json.loads(payload))
    if scene.scene_id != scene_id:
        raise ValueError("scene payload identity was inconsistent")
    return scene, source


def story_node(
    store: WorldStore, scene_id: str, version: str,
) -> tuple[DailyStoryGraph, StoryGraphNode] | None:
    raw = store.get_meta(f"story_scene_node:{scene_id}")
    if raw is None:
        return None
    reference = json.loads(raw)
    if not isinstance(reference, dict):
        raise ValueError("story scene reference was invalid")
    record = store.get_daily_story_graph(int(reference["day_index"]), version)
    if record is None or not isinstance(record["graph"], Mapping):
        raise ValueError("daily story graph was unavailable")
    graph = DailyStoryGraph.from_dict(record["graph"])
    return graph, graph.node(str(reference["node_id"]))


def record_request(store: WorldStore, kind: Literal["ack", "order"], request: Mapping[str, Any]) -> None:
    """Claim the request ID inside the same transaction as the action."""
    key = f"bridge_{kind}_request:{request['request_id']}"
    encoded = json.dumps(dict(request), separators=(",", ":"), sort_keys=True)
    prior = store.get_meta(key)
    if prior is not None and prior != encoded:
        raise BridgeError(409, "request_id_conflict", "request_id was already used with different content")
    if prior is None:
        store.set_meta(key, encoded)


def remember_dialogue(store: WorldStore, scene: ScenePackage, source: Mapping[str, Any] | int) -> None:
    """Only real conversations create memories. Jill does not own an agent memory."""
    is_customer = scene.order is not None or "_customer_" in scene.scene_id
    if not scene.lines or (not is_customer and not all(line.line_id.startswith("dialogue_") for line in scene.lines)):
        return
    speakers = tuple(dict.fromkeys(line.speaker_id for line in scene.lines if line.speaker_id))
    if isinstance(source, int):
        source = store.get_event(source)
        if source is None:
            raise KeyError("dialogue source event was missing")
    source_event_id = source["event_id"]
    present = source["payload"].get("participants", ())
    if not isinstance(present, (list, tuple)):
        present = ()
    participants = list(dict.fromkeys(
        p for p in (*speakers, *present) if isinstance(p, str) and p in narrative.AGENT_IDS
    ))
    if not participants:
        return
    names = {agent.agent_id: agent.display_name for agent in store.list_agents()}
    memory_id = store.append_event(
        store.current_tick, "agent_dialogue_completed", participants[0],
        participants[1] if len(participants) > 1 else None,
        {
            "scene_id": scene.scene_id, "source_event_id": source_event_id,
            "participants": list(speakers),
            "summary": f"参与者：{', '.join(speakers)}；已为每位在场角色保存独立视角摘要。",
        },
    )
    lines = [
        (line.speaker_id, f"{names.get(line.speaker_id, line.speaker_id)}：{line.text}")
        for line in scene.lines if line.speaker_id in narrative.AGENT_IDS
    ]
    for observer in participants:
        name = names.get(observer, observer)
        direct = " / ".join(line for speaker, line in lines if speaker == observer)
        heard = " / ".join(line for speaker, line in lines if speaker != observer)
        for kind, importance, confidence, text, prefix in (
            ("direct", 0.75, 0.95, direct, f"以{name}的视角，记录这次公开对话中亲自参与的交谈。自己的言行："),
            ("heard", 0.65, 0.82, heard, f"以{name}的视角，记录这次公开对话中听到的其他角色谈话："),
        ):
            if text:
                store.append_memory(
                    observer, memory_id, importance, (prefix + text)[:480],
                    {"dialogue", "va11_hall_a", *speakers}, source_type=kind,
                    confidence=confidence, visibility="participants",
                    canonical_key=f"dialogue:{scene.scene_id}:{observer}:{kind}",
                )


def persist_transcript(
    store: WorldStore, *, story_day: int, scene_id: str, lines: list[dict[str, str]],
) -> None:
    receipt = f"dialogue_transcript:{scene_id}"
    if store.get_meta(receipt) is not None:
        return
    payload = {"story_day": story_day, "scene_id": scene_id, "lines": lines}
    # Older saves may have a transcript but no separate receipt.
    if not store.has_transcript(scene_id, story_day, lines):
        store.append_event(store.current_tick, "dialogue_transcript", None, payload=payload)
    store.set_meta_record(receipt, **payload)
