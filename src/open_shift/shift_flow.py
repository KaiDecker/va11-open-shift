"""Commit scene acknowledgements and advance one shift inside SQLite transactions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import scene_history
from .bridge import BridgeError
from .diagnostics import emit_dialogue_transcript
from .engine import SimulationEngine
from .store import WorldStore, story_day_for_scene
from .story_graph import StoryNodeKind


def release_legacy_save_gate(store: WorldStore) -> None:
    if store.get_meta("shift_phase") == "save_required":
        store.set_meta("shift_phase", "playing")


def _settle(store: WorldStore, day: int, *, recovered: bool = False) -> None:
    income = int(store.get_meta("player_shift_income", "0") or 0)
    store.set_meta(f"player_shift_income_day_{day}", income)
    store.set_meta("player_shift_income", 0)
    store.set_meta("last_completed_story_day", day)
    store.set_meta("current_story_day", day + 1)
    store.set_meta("shift_phase", "playing")
    turns = SimulationEngine.advance_shift(store)
    store.append_event(
        store.current_tick, "player_shift_completed", None,
        payload={
            "story_day": day, "income": income, "next_story_day": day + 1, "agent_turns": turns,
            **({"recovered": True} if recovered else {}),
        },
    )


def resume_day(store: WorldStore) -> int:
    """The game can leave the bar before it sends the final acknowledgement."""
    release_legacy_save_gate(store)
    day = int(store.get_meta("current_story_day", "1") or 1)
    if store.has_completed_daily_story(day):
        _settle(store, day, recovered=True)
        return day + 1
    return day


def _advance_node(store: WorldStore, scene_id: str, version: str) -> None:
    reference = scene_history.story_node(store, scene_id, version)
    if reference is None:
        return
    graph, node = reference
    if node.kind is StoryNodeKind.RESULT_DIALOGUE:
        next_id = graph.node(str(node.next_node_id)).next_node_id
        if next_id is not None and next_id == graph.break_arrival_id:
            store.set_meta(f"break_pending_day_{graph.day_index}", 1)
    elif node.kind is StoryNodeKind.INTERLUDE:
        next_id = node.next_node_id
    else:
        # An arrival stays active until a drink is served.
        return
    store.advance_daily_story_cursor(graph.day_index, version, node.node_id, next_id)


def _advance_interlude(store: WorldStore, scene_id: str) -> bool:
    """Return True only for a late acknowledgement of a recovered settlement."""
    if scene_id.startswith("break_day_"):
        day = int(scene_id.removeprefix("break_day_"))
        store.set_meta(f"break_pending_day_{day}", 0)
    elif scene_id.startswith("music_selection_day_"):
        day = int(scene_id.removeprefix("music_selection_day_"))
        store.set_meta(f"music_selected_day_{day}", 1)
    elif scene_id.startswith("settlement_day_"):
        day = int(scene_id.removeprefix("settlement_day_"))
        current = int(store.get_meta("current_story_day", "1") or 1)
        if day == current:
            _settle(store, day)
        elif day + 1 == current and day == int(store.get_meta("last_completed_story_day", "0") or 0):
            return True
        else:
            raise BridgeError(409, "story_day_mismatch", "the settlement did not match the current story day")
    return False


def acknowledge(store: WorldStore, request: Mapping[str, Any], version: str) -> None:
    scene_id = str(request["scene_id"])
    ack_key = f"bridge_ack:{scene_id}"
    with store.transaction():
        scene, source = scene_history.issued_scene(store, scene_id)
        expected = "order_started" if scene.order is not None else "continued_in_bar"
        if request["outcome"] != expected:
            raise BridgeError(409, "scene_outcome_mismatch", "scene acknowledgement did not match its interaction")
        scene_history.record_request(store, "ack", request)
        if store.get_meta(ack_key) is not None:
            return
        _advance_node(store, scene_id, version)
        recovered = _advance_interlude(store, scene_id)
        payload = {
            "scene_id": scene_id, "client_session_id": request["client_session_id"], "outcome": expected,
        }
        if recovered:
            payload["recovered"] = True
        else:
            if scene_id.startswith("music_selection_day_") and request.get("music_source") is not None:
                payload["music_source"] = str(request["music_source"])
            if source is not None:
                scene_history.remember_dialogue(store, scene, source)
            lines = [
                {"line_id": line.line_id, "speaker_id": line.speaker_id or "", "text": line.text}
                for line in scene.lines
            ]
            day = story_day_for_scene(scene_id)
            scene_history.persist_transcript(store, story_day=day, scene_id=scene_id, lines=lines)
        event_id = store.append_event(store.current_tick, "player_scene_ack", None, payload=payload)
        store.set_meta(ack_key, event_id)

    # A rolled-back acknowledgement must never appear in the dialogue log.
    if not recovered:
        emit_dialogue_transcript(day, scene_id, lines)
