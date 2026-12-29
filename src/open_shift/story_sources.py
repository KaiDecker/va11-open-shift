"""Read the part of the event ledger that belongs to a given shift."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from itertools import product
from typing import Any

from . import narrative, off_duty, recollections
from .drinks import VisitPreference
from .event_schedule import _SCHEDULED_PUBLIC_EVENTS
from .models import DAY_MINUTES
from .providers import REST_THRESHOLD
from .rules import BAR_VISIT_COST
from .store import WorldStore
from .story_graph import MAX_DAILY_CUSTOMERS
from .world_events import (
    CODE_OWNED_DAY_ONE_EVENTS,
    EVENT_CATEGORIES,
    CityEventChainStage,
    PublicWorldEvent,
    character_story_arcs_for_day,
    tablet_chain_stage_item,
    tablet_feed_item,
)


_REGULARS = ("alma", "sei", "dorothy", "stella")
_NARRATIVE_EVENT_TYPES = (
    *off_duty.TOPICS, "talked", "bar_visited", "story_arc_resolved", "goal_completed",
    "public_world_event", "city_event_chain_stage", "character_story_stage",
)
_SCHEDULED_DAYS = {
    event.event_key: day for day, entries in _SCHEDULED_PUBLIC_EVENTS.items() for event in entries
}
_PUBLIC_FIELDS = ("category", "status", "headline", "summary", "affected_agents")


def _selected_id(store: WorldStore, record: Mapping[str, Any]) -> int | None:
    event_id = record.get("event_id")
    key = record.get("event_key")
    if event_id is None and isinstance(key, str):
        event_id = store.meta_record(f"scheduled_public_event:{key}").get("event_id")
    try:
        return int(event_id) if event_id is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def visible_events(
    store: WorldStore, day: int, *types: str, newest_first: bool = False, limit: int | None = None,
) -> Iterator[dict[str, Any]]:
    """The simulation tick is shared by prefetched days. Use the publication receipts."""
    records = store.iter_events(*types, newest_first=newest_first, limit=limit)
    future_ids: set[int] = set()
    future_keys: set[str] = set()
    if not types or "public_world_event" in types:
        for selection in store.future_selections(day):
            key = selection.get("event_key")
            event_id = _selected_id(store, selection)
            if event_id is not None:
                future_ids.add(event_id)
            elif isinstance(key, str):
                future_keys.add(key)
    for record in records:
        payload = record["payload"]
        if record["event_type"] == "public_world_event":
            key = payload.get("event_key")
            if record["event_id"] in future_ids or key in future_keys:
                continue
            # Some older saves only recorded the individual event, without a day selection.
            if _SCHEDULED_DAYS.get(key, 0) > day and _selected_id(store, payload) == record["event_id"]:
                continue
        elif record["event_type"] in {"city_event_chain_stage", "character_story_stage"} and int(payload["stage_day"]) > day:
            continue
        yield record


def generation_context(store: WorldStore, day: int, seed: int) -> dict[str, Any]:
    recent = []
    for record in visible_events(store, day, "public_world_event", "character_story_stage", newest_first=True):
        payload = record["payload"]
        item = {key: payload[key] for key in ("event_key", *_PUBLIC_FIELDS) if key in payload}
        if item:
            recent.append(item)
        if len(recent) == 8:
            break
    return {
        "day": day,
        "world_seed": seed,
        "allowed_categories": sorted(EVENT_CATEGORIES),
        "allowed_agents": list(narrative.AGENT_IDS),
        "recent_events": recent[::-1],
    }


def public_event_for_day(store: WorldStore, day: int) -> dict[str, Any] | None:
    """Prefer the selected event, then the latest visible city stage or Day 1 news."""
    for source in ("llm", "scheduled"):
        selection = store.meta_record(f"{source}_public_event_selection:{day}")
        event_id = _selected_id(store, selection)
        if event_id is not None:
            event = store.get_event(event_id)
            if event and event["event_type"] == "public_world_event":
                return event
        key = selection.get("event_key")
        if isinstance(key, str) and (event := store.public_event(key)) is not None:
            return event
    stage = max(
        visible_events(store, day, "city_event_chain_stage"),
        key=lambda event: int(event["payload"]["stage_day"]), default=None,
    )
    if stage is not None or day != 1:
        return stage
    # A custom headline takes precedence over the three built-in articles.
    latest = None
    for event in visible_events(store, day, "public_world_event", newest_first=True):
        latest = latest or event
        if not event["payload"]["event_key"].startswith("city_news_day_1_"):
            return event
    return latest


def with_public_context(
    event: Mapping[str, Any], public_event: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if public_event is None or event["event_type"] == "public_world_event":
        return dict(event)
    public = public_event["payload"]
    context = {key: public[key] for key in _PUBLIC_FIELDS if key in public}
    return {**event, "payload": {**event["payload"], "public_world_event_context": context}}


def _tablet_items(store: WorldStore, day: int) -> Iterator[dict[str, Any]]:
    has_news = False
    for row in visible_events(store, day, "public_world_event", newest_first=True):
        has_news = True
        yield tablet_feed_item(row["event_id"], row["tick"], PublicWorldEvent.from_dict(row["payload"]))
    if day == 1 and not has_news:
        for index, event in enumerate(CODE_OWNED_DAY_ONE_EVENTS, start=1):
            yield tablet_feed_item(1000000 + index, 0, event)
    for row in visible_events(store, day, "city_event_chain_stage", newest_first=True):
        payload = row["payload"]
        stage = CityEventChainStage(
            str(payload["chain_id"]), int(payload["stage_day"]),
            str(payload["lifecycle"]), str(payload["status"]),
            str(payload["headline"]), str(payload["summary"]), tuple(payload["affected_agents"]),
        )
        yield tablet_chain_stage_item(row["event_id"], row["tick"], stage)


def tablet_feed(store: WorldStore, limit: int) -> dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 8:
        raise ValueError("tablet feed limit must be between 1 and 8")
    day = int(store.get_meta("current_story_day", "1") or 1)
    items = []
    seen_keys = set()
    seen_content = set()
    for item in _tablet_items(store, day):
        content = (item["headline"], item["summary"])
        if item["event_key"] in seen_keys or content in seen_content:
            continue
        items.append(item)
        seen_keys.add(item["event_key"])
        seen_content.add(content)
        if len(items) == limit:
            break
    return {"world_day": day, "items": items}


def _rotation(day: int) -> tuple[str, ...]:
    start = (day - 1) % len(_REGULARS)
    return _REGULARS[start:] + _REGULARS[:start]


def _return_visits(store: WorldStore, day: int) -> tuple[dict[str, Any], ...]:
    """Choose guests as before, then give each one a recent, less familiar story."""
    actions = {guest: [] for guest in _REGULARS}
    now = store.current_tick
    for event in store.iter_events(*off_duty.TOPICS, newest_first=True):
        if event["tick"] <= now - DAY_MINUTES:
            break
        actor = event["actor_id"]
        # A resolved invitation or promise must not be retold as still pending.
        payload = event["payload"]
        due = payload.get("due_tick", payload.get("proposed_tick"))
        if actor in actions and event["tick"] <= now and (due is None or due > now):
            actions[actor].append(event)

    yesterday = store.served_orders(day - 1)
    agents = {agent.agent_id: agent for agent in store.list_agents()}

    def priority(customer: str) -> tuple[bool, ...]:
        actor = agents[customer]
        preference = VisitPreference.from_services(store.recent_services(customer, day - 1))
        needs_break = (
            actor.fatigue >= REST_THRESHOLD or actor.money < BAR_VISIT_COST
            or (preference.missed and not preference.retry)
        )
        # A night off guarantees the next visit. Rotation breaks ties.
        return customer in yesterday, needs_break, not preference.retry, actor.location != "va11_hall_a"

    seats = [c for c in _rotation(day) if actions[c] and c in agents]
    seats.sort(key=priority)
    return _visit_topics(store, day, {c: actions[c] for c in seats[:MAX_DAILY_CUSTOMERS]})


class _VisitHistory:
    """Only preceding completed shifts can influence a visit, even after a restart."""

    def __init__(self, store: WorldStore, day: int) -> None:
        self.previous: dict[str, str] = {}
        self.openings: dict[tuple[str, str, int], int] = {}
        self.exchanges: dict[tuple[str, int], int] = {}
        self.recent: dict[str, list[tuple[int, str, str]]] = {}
        self.recaps: set[str] = set()
        self.questions: set[str] = set()
        self.sequences: set[tuple[str, tuple[str, str]]] = set()
        for v in store.recent_visit_sources(day):
            if v.scene_id and v.day >= day - 5:
                self.recent.setdefault(v.guest, []).append((v.day, v.kind, v.scene_id))
            if v.earlier and v.category != "wrong" and v.day >= day - 30:
                if v.day >= day - 7:
                    self.recaps.add(v.guest)
                    self.questions.add(v.kind)
                self.sequences.add((v.guest, v.earlier))
            self.previous[v.guest] = v.kind
            self.openings[v.guest, v.kind, v.variant] = v.day
            self.exchanges[v.kind, v.variant] = v.day

    def choice(self, event: Mapping[str, Any]) -> tuple[int, int, int]:
        guest, kind = event["actor_id"], event["event_type"]
        # Rotate the guest's own words and the subject shared by different guests.
        return min(
            (self.openings.get((guest, kind, i), 0), self.exchanges.get((kind, i), 0), i)
            for i in range(len(off_duty.TOPICS[kind]))
        )


def _visit_topics(
    store: WorldStore, day: int, actions: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, Any], ...]:
    history = _VisitHistory(store, day)
    options = []
    scores = {}
    for guest, events in actions.items():
        # Evaluate each subject once, not once per combination of all three seats.
        by_kind = {}
        for event in events:
            by_kind.setdefault(event["event_type"], event)
        for kind, event in by_kind.items():
            last, shared, _ = history.choice(event)
            # Once a script is familiar, prefer a genuine connection over rerunning it.
            linked = last and recollections.for_visit(store, day, guest, kind, history.recent.get(guest, []))
            scores[guest, kind] = (
                kind == history.previous.get(guest), bool(last) and day - last <= 30,
                bool(last), -bool(linked), last, shared,
            )
        options.append(by_kind.values())

    def rank(group: tuple[dict[str, Any], ...]) -> tuple[int, ...]:
        topics = {e["event_type"] for e in group}
        values = (scores[e["actor_id"], e["event_type"]] for e in group)
        return -len(topics), *map(sum, zip(*values))

    return min(product(*options), key=rank)


def visit_event(store: WorldStore, day: int, event: dict[str, Any]) -> dict[str, Any]:
    if event["event_type"] not in off_duty.TOPICS:
        return event
    history = _VisitHistory(store, day)
    last, _, index = history.choice(event)
    guest = event["actor_id"]
    recall = recollections.for_visit(store, day, guest, event["event_type"], history.recent.get(guest, []))
    result = {**event, "dialogue_variant": index, "recall": recall}
    # Keep a day recap occasional, with a different question and a different pair of facts.
    if (last and not recall and event.get("event_id")
            and guest not in history.recaps and event["event_type"] not in history.questions):
        earlier = store.earlier_activities(guest, event["tick"], store.current_tick - DAY_MINUTES, event["event_id"])
        sequence = off_duty.lead_in(result, earlier)
        if sequence and (guest, sequence) not in history.sequences:
            result["earlier_actions"] = sequence
    return result


def daily_sources(store: WorldStore, day: int) -> tuple[dict[str, Any], ...]:
    if (
        day > 1 and not character_story_arcs_for_day(day)
        and store.get_meta("last_completed_story_day") == str(day - 1)
    ):
        visits = _return_visits(store, day)
        if len(visits) == MAX_DAILY_CUSTOMERS:
            return visits
    # Scripted days and older saves without a complete action history.
    events = visible_events(store, day, *_NARRATIVE_EVENT_TYPES)
    selected = select_sources(events, day)
    if not selected:
        raise ValueError("world did not contain a story source event")
    return selected


def select_sources(
    events: Iterable[dict[str, Any]], story_day: int | None = None,
) -> tuple[dict[str, Any], ...]:
    """Seat today's character arcs first, then rotate customers using their latest event."""
    today = {}
    latest: OrderedDict[str, dict[str, Any]] = OrderedDict()
    public = {}
    for event in events:
        kind = event["event_type"]
        if kind not in _NARRATIVE_EVENT_TYPES:
            continue
        stage_day = int(event.get("payload", {}).get("stage_day", 0))
        if story_day is not None and stage_day > story_day:
            continue
        customer = narrative.customer(narrative.participants(event))
        if kind == "character_story_stage" and (story_day is None or stage_day == story_day):
            today.setdefault(customer, event)
        if kind == "public_world_event":
            public.setdefault(customer, event)
        latest[customer] = event
        latest.move_to_end(customer)

    if story_day is not None and (today or story_day > 1):
        seats = _rotation(story_day)
        selected = [today[c] for c in seats if c in today]
        selected.extend(latest[c] for c in seats if c not in today and c in latest)
        return tuple(selected[:MAX_DAILY_CUSTOMERS])

    # Legacy graphs without a day use the first public stories in reverse
    # seating order, with newer social events filling any empty seats.
    preferred = today or public
    selected = list(preferred.values())
    selected.extend(latest[c] for c in reversed(latest) if c not in preferred)
    result = tuple(selected[:MAX_DAILY_CUSTOMERS])
    return result if today else result[::-1]
