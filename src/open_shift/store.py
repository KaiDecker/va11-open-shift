from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator, NamedTuple

from .diagnostics import emit_timing
from .models import (
    AgentState,
    Commitment,
    Goal,
    GoalStatus,
    Invitation,
    Memory,
    Relationship,
    ScheduledEvent,
    StoryArc,
)


SCHEMA_VERSION = 5
_ERROR_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@lru_cache(maxsize=256)
def _memory_tags(encoded: str) -> tuple[str, ...]:
    """Different memories frequently share identical immutable tag lists."""
    return tuple(json.loads(encoded))


_SCENE_DAY = re.compile(r"(?:^|_)day_([0-9]+)(?:_|$)")
_STORY_RECEIPTS = {
    "bridge_ack", "bridge_ack_request", "bridge_open", "bridge_scene",
    "bridge_scene_payload", "bridge_order", "bridge_order_request",
    "story_scene_node", "story_materialized_scene", "dialogue_transcript",
}


def story_day_for_scene(scene_id: str) -> int:
    """Read a whole day token from an ambient scene, customer node or order ID."""
    match = _SCENE_DAY.search(scene_id)
    return int(match.group(1)) if match else 0


def _receipt_matches_day(key: str, value: str, day: int) -> bool:
    """Inspect identifiers only. Dialogue text and client request IDs are opaque."""
    if key in {f"break_pending_day_{day}", f"music_selected_day_{day}"}:
        return True
    kind, _, identifier = key.partition(":")
    if kind not in _STORY_RECEIPTS:
        return False
    if kind not in {"bridge_open", "bridge_ack_request", "bridge_order_request"}:
        # Local materialized scenes include a version prefix.
        if story_day_for_scene(identifier.rsplit(":", 1)[-1]) == day:
            return True
    try:
        record = json.loads(value)
    except (TypeError, ValueError):
        return False
    if not isinstance(record, dict):
        return False
    if record.get("story_day") == day or record.get("day_index") == day:
        return True
    for item in (record, record.get("scene"), record.get("order")):
        if isinstance(item, dict) and any(
            story_day_for_scene(str(item.get(field, ""))) == day
            for field in ("scene_id", "node_id", "order_id", "story_node_id")
        ):
            return True
    return False


class ServedVisit(NamedTuple):
    day: int
    guest: str
    kind: str
    variant: int
    scene_id: str
    category: str
    drink: str
    tasting: int | str | None
    earlier: tuple[str, str] | None


class WorldStore:
    """SQLite persistence boundary for all authoritative world state."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Multiple bridge workers can finish a scene while the next day's
        # skeleton is being persisted. WAL handles readers, but writers still
        # need a bounded wait instead of failing the player's READY click.
        self._conn = sqlite3.connect(self.path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._transaction_depth = 0
        self._create_schema()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> WorldStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Nestable transaction used to atomically commit one world action."""

        outermost = self._transaction_depth == 0
        if outermost:
            self._conn.execute("BEGIN IMMEDIATE")
        self._transaction_depth += 1
        try:
            yield
        except BaseException:
            self._transaction_depth -= 1
            if outermost:
                self._conn.rollback()
            raise
        else:
            self._transaction_depth -= 1
            if outermost:
                self._conn.commit()

    @contextmanager
    def _write_scope(self) -> Iterator[None]:
        if self._transaction_depth > 0:
            yield
        else:
            with self._conn:
                yield

    def _create_schema(self) -> None:
        with self._write_scope():
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS world_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    location TEXT NOT NULL,
                    money INTEGER NOT NULL CHECK (money >= 0),
                    fatigue REAL NOT NULL CHECK (fatigue >= 0 AND fatigue <= 1),
                    mood TEXT NOT NULL,
                    daily_wake_minute INTEGER NOT NULL CHECK (
                        daily_wake_minute >= 0 AND daily_wake_minute < 1440
                    )
                );

                CREATE TABLE IF NOT EXISTS relationships (
                    source_id TEXT NOT NULL REFERENCES agents(agent_id),
                    target_id TEXT NOT NULL REFERENCES agents(agent_id),
                    trust REAL NOT NULL CHECK (trust >= -1 AND trust <= 1),
                    warmth REAL NOT NULL CHECK (warmth >= -1 AND warmth <= 1),
                    debt INTEGER NOT NULL,
                    last_change_reason TEXT NOT NULL DEFAULT 'initial',
                    PRIMARY KEY (source_id, target_id),
                    CHECK (source_id <> target_id)
                );

                CREATE TABLE IF NOT EXISTS goals (
                    goal_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                    kind TEXT NOT NULL,
                    target_id TEXT REFERENCES agents(agent_id),
                    target_value REAL NOT NULL,
                    priority REAL NOT NULL CHECK (priority >= 0 AND priority <= 1),
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tick INTEGER NOT NULL CHECK (tick >= 0),
                    event_type TEXT NOT NULL,
                    actor_id TEXT,
                    target_id TEXT,
                    payload_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_tick
                ON events(tick, event_id);

                CREATE INDEX IF NOT EXISTS idx_events_type
                ON events(event_type, event_id);

                CREATE INDEX IF NOT EXISTS idx_served_customer
                ON events(actor_id, event_id) WHERE event_type = 'drink_served';

                CREATE INDEX IF NOT EXISTS idx_transcript_scene
                ON events(json_extract(payload_json, '$.scene_id'))
                WHERE event_type = 'dialogue_transcript';

                CREATE INDEX IF NOT EXISTS idx_public_event_key
                ON events(json_extract(payload_json, '$.event_key'))
                WHERE event_type = 'public_world_event';

                CREATE TABLE IF NOT EXISTS memories (
                    memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id TEXT NOT NULL REFERENCES agents(agent_id),
                    event_id INTEGER NOT NULL REFERENCES events(event_id),
                    importance REAL NOT NULL CHECK (importance >= 0 AND importance <= 1),
                    summary TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'direct',
                    confidence REAL NOT NULL DEFAULT 0.8 CHECK (confidence >= 0 AND confidence <= 1),
                    visibility TEXT NOT NULL DEFAULT 'private',
                    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
                    canonical_key TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_memories_agent
                ON memories(agent_id, memory_id);

                CREATE TABLE IF NOT EXISTS invitations (
                    invitation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    inviter_id TEXT NOT NULL REFERENCES agents(agent_id),
                    invitee_id TEXT NOT NULL REFERENCES agents(agent_id),
                    location TEXT NOT NULL,
                    proposed_tick INTEGER NOT NULL CHECK (proposed_tick >= 0),
                    status TEXT NOT NULL CHECK (
                        status IN ('pending', 'accepted', 'declined')
                    ),
                    created_event_id INTEGER NOT NULL REFERENCES events(event_id),
                    CHECK (inviter_id <> invitee_id)
                );

                CREATE INDEX IF NOT EXISTS idx_invitations_participants
                ON invitations(inviter_id, invitee_id, status, proposed_tick);

                CREATE TABLE IF NOT EXISTS commitments (
                    commitment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id TEXT NOT NULL REFERENCES agents(agent_id),
                    target_id TEXT NOT NULL REFERENCES agents(agent_id),
                    due_tick INTEGER NOT NULL CHECK (due_tick >= 0),
                    status TEXT NOT NULL CHECK (
                        status IN ('pending', 'fulfilled', 'broken')
                    ),
                    created_event_id INTEGER NOT NULL REFERENCES events(event_id),
                    resolved_event_id INTEGER REFERENCES events(event_id),
                    CHECK (actor_id <> target_id)
                );

                CREATE INDEX IF NOT EXISTS idx_commitments_actor_due
                ON commitments(actor_id, status, due_tick);

                CREATE TABLE IF NOT EXISTS story_arcs (
                    arc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id TEXT NOT NULL REFERENCES agents(agent_id),
                    target_id TEXT REFERENCES agents(agent_id),
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('active', 'resolved')),
                    progress INTEGER NOT NULL CHECK (progress >= 0),
                    required_progress INTEGER NOT NULL CHECK (required_progress > 0),
                    created_tick INTEGER NOT NULL CHECK (created_tick >= 0),
                    resolved_tick INTEGER CHECK (resolved_tick >= created_tick)
                );

                CREATE INDEX IF NOT EXISTS idx_story_arcs_owner
                ON story_arcs(owner_id, status, arc_id);

                CREATE TABLE IF NOT EXISTS scheduled_events (
                    schedule_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tick INTEGER NOT NULL CHECK (tick >= 0),
                    event_type TEXT NOT NULL,
                    actor_id TEXT REFERENCES agents(agent_id),
                    payload_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_schedule_due
                ON scheduled_events(tick, schedule_id);

                CREATE TABLE IF NOT EXISTS daily_story_graphs (
                    day_index INTEGER NOT NULL CHECK (day_index >= 1),
                    generation_version TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN ('generating', 'ready', 'failed')
                    ),
                    source_tick INTEGER NOT NULL CHECK (source_tick >= 0),
                    source_event_ids_json TEXT NOT NULL,
                    graph_json TEXT,
                    error_code TEXT,
                    attempt_count INTEGER NOT NULL CHECK (attempt_count >= 1),
                    PRIMARY KEY (day_index, generation_version),
                    CHECK (
                        (status = 'ready' AND graph_json IS NOT NULL AND error_code IS NULL)
                        OR (status = 'generating' AND graph_json IS NULL AND error_code IS NULL)
                        OR (status = 'failed' AND graph_json IS NULL AND error_code IS NOT NULL)
                    )
                );

                CREATE TABLE IF NOT EXISTS daily_story_progress (
                    day_index INTEGER NOT NULL,
                    generation_version TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('active', 'completed')),
                    current_node_id TEXT,
                    committed_branch_count INTEGER NOT NULL DEFAULT 0
                        CHECK (committed_branch_count >= 0),
                    PRIMARY KEY (day_index, generation_version),
                    FOREIGN KEY (day_index, generation_version)
                        REFERENCES daily_story_graphs(day_index, generation_version),
                    CHECK (
                        (status = 'active' AND current_node_id IS NOT NULL)
                        OR (status = 'completed' AND current_node_id IS NULL)
                    )
                );

                CREATE TABLE IF NOT EXISTS story_branch_commits (
                    day_index INTEGER NOT NULL,
                    generation_version TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    arrival_node_id TEXT NOT NULL,
                    result_node_id TEXT NOT NULL,
                    category TEXT NOT NULL CHECK (
                        category IN ('exact', 'acceptable', 'wrong', 'special')
                    ),
                    service_event_id INTEGER NOT NULL UNIQUE REFERENCES events(event_id),
                    income_delta INTEGER NOT NULL CHECK (income_delta >= 0),
                    PRIMARY KEY (day_index, generation_version, order_id),
                    UNIQUE (order_id),
                    FOREIGN KEY (day_index, generation_version)
                        REFERENCES daily_story_graphs(day_index, generation_version)
                );
                """
            )
            # Additive migration keeps Stage 21 databases readable in place.
            columns = {str(row["name"]) for row in self._conn.execute("PRAGMA table_info(memories)")}
            relationship_columns = {str(row["name"]) for row in self._conn.execute("PRAGMA table_info(relationships)")}
            if "last_change_reason" not in relationship_columns:
                self._conn.execute(
                    "ALTER TABLE relationships ADD COLUMN last_change_reason TEXT NOT NULL DEFAULT 'legacy'"
                )
            for name, definition in (
                ("source_type", "TEXT NOT NULL DEFAULT 'legacy'"),
                ("confidence", "REAL NOT NULL DEFAULT 0.5"),
                ("visibility", "TEXT NOT NULL DEFAULT 'private'"),
                ("archived", "INTEGER NOT NULL DEFAULT 0"),
                ("canonical_key", "TEXT"),
            ):
                if name not in columns:
                    self._conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_agent_active ON memories(agent_id, archived, memory_id)"
            )
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_active_canonical
                ON memories(agent_id, canonical_key)
                WHERE canonical_key IS NOT NULL AND archived = 0
                """
            )
            self._conn.execute(
                """
                INSERT INTO world_meta(key, value) VALUES('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO world_meta(key, value) VALUES('current_tick', '0')"
            )

    def set_meta(self, key: str, value: str | int) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO world_meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM world_meta WHERE key = ?", (key,)
        ).fetchone()
        return default if row is None else str(row["value"])

    def set_meta_record(self, key: str, **fields: Any) -> None:
        self.set_meta(key, _json_dump(fields))

    def meta_record(self, key: str) -> dict[str, Any]:
        """Read an optional receipt, including saves that predate it."""
        raw = self.get_meta(key)
        if raw:
            try:
                value = json.loads(raw)
                if isinstance(value, dict):
                    return value
            except ValueError:
                pass
        return {}

    def future_selections(self, day: int) -> Iterator[dict[str, Any]]:
        """Read only receipts for days that are not yet visible to the player."""
        for prefix in ("scheduled_public_event_selection:", "llm_public_event_selection:"):
            rows = self._conn.execute(
                "SELECT value FROM world_meta WHERE key GLOB ? AND CAST(substr(key, ?) AS INTEGER) > ?",
                (prefix + "*", len(prefix) + 1, day),
            )
            for row in rows:
                try:
                    record = json.loads(row["value"])
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record

    @property
    def current_tick(self) -> int:
        return int(self.get_meta("current_tick", "0") or 0)

    def set_current_tick(self, tick: int) -> None:
        if tick < self.current_tick:
            raise ValueError("world time cannot move backwards")
        self.set_meta("current_tick", tick)

    def get_daily_story_graph(
        self, day_index: int, generation_version: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM daily_story_graphs
            WHERE day_index = ? AND generation_version = ?
            """,
            (day_index, generation_version),
        ).fetchone()
        if row is None:
            return None
        return {
            "day_index": int(row["day_index"]),
            "generation_version": str(row["generation_version"]),
            "status": str(row["status"]),
            "source_tick": int(row["source_tick"]),
            "source_event_ids": tuple(json.loads(row["source_event_ids_json"])),
            "graph": json.loads(row["graph_json"]) if row["graph_json"] else None,
            "error_code": row["error_code"],
            "attempt_count": int(row["attempt_count"]),
        }

    def switch_daily_story_mode(
        self, day: int, old_version: str, new_version: str, graph: Mapping[str, Any]
    ) -> None:
        """Move an active cursor and its commits to a compatible dialogue graph."""
        with self.transaction():
            old = self.get_daily_story_graph(day, old_version)
            progress = self.get_daily_story_progress(day, old_version)
            if old is None or progress is None or progress["status"] != "active":
                raise ValueError("mode switch requires an active story")
            if self.get_daily_story_graph(day, new_version) is not None:
                raise ValueError("conflicting story graphs during mode switch")
            self.begin_daily_story_graph(
                day, new_version, old["source_tick"], old["source_event_ids"]
            )
            self.complete_daily_story_graph(day, new_version, graph)
            self._conn.execute(
                """UPDATE daily_story_progress
                   SET current_node_id = ?, committed_branch_count = ?
                   WHERE day_index = ? AND generation_version = ?""",
                (progress["current_node_id"], progress["committed_branch_count"], day, new_version),
            )
            self._conn.execute(
                """UPDATE story_branch_commits SET generation_version = ?
                   WHERE day_index = ? AND generation_version = ?""",
                (new_version, day, old_version),
            )
            self._conn.execute(
                "DELETE FROM daily_story_progress WHERE day_index = ? AND generation_version = ?",
                (day, old_version),
            )
            self._conn.execute(
                "DELETE FROM daily_story_graphs WHERE day_index = ? AND generation_version = ?",
                (day, old_version),
            )
            # Request IDs can recur after a launcher restart. Only invalidate
            # scene replies. ACKs, served orders and transcript receipts stand.
            rows = self._conn.execute(
                "SELECT key, value FROM world_meta WHERE key GLOB 'bridge_open:*'"
            )
            stale = [(k,) for k, v in rows if _receipt_matches_day(k, v, day)]
            self._conn.executemany("DELETE FROM world_meta WHERE key = ?", stale)

    def migrate_incompatible_daily_story(
        self, day_index: int, generation_version: str
    ) -> dict[str, Any] | None:
        """Discard only an interrupted old-version shift and reset its gates.

        Story graphs are executable cursors, so replaying one from an older
        generation can skip the current opening/music flow.  The world events
        which produced the graph remain intact; only bridge-owned scenes,
        service effects, and dialogue memories for the active day are removed.
        Completed prior days are never touched.
        """
        old_rows = self._conn.execute(
            """
            SELECT g.generation_version FROM daily_story_graphs AS g
            LEFT JOIN daily_story_progress AS p USING (day_index, generation_version)
            WHERE g.day_index = ? AND g.generation_version <> ?
              AND (p.status IS NULL OR p.status = 'active')
            """,
            (day_index, generation_version),
        ).fetchall()
        if not old_rows or self.has_completed_daily_story(day_index):
            return None

        delete_event_ids: set[int] = set()
        for row in self._conn.execute(
            "SELECT service_event_id FROM story_branch_commits WHERE day_index = ?",
            (day_index,),
        ).fetchall():
            delete_event_ids.add(int(row[0]))
        event_rows = self._conn.execute(
            "SELECT event_id, event_type, payload_json FROM events"
        ).fetchall()
        for row in event_rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                payload = {}
            scene_id = str(payload.get("scene_id", "")) if isinstance(payload, dict) else ""
            if (
                isinstance(payload, dict)
                and payload.get("story_day") == day_index
                and row["event_type"] in {
                    "drink_served",
                    "agent_dialogue_completed",
                    "player_scene_ack",
                    "dialogue_provider_error",
                    "dialogue_provider_fallback",
                    "dialogue_validation_fallback",
                    "dialogue_transcript",
                }
            ) or story_day_for_scene(scene_id) == day_index:
                delete_event_ids.add(int(row["event_id"]))
        # Remove the referencing commits before their service events; foreign
        # keys are enabled on every WorldStore connection.
        self._conn.execute("DELETE FROM story_branch_commits WHERE day_index = ?", (day_index,))
        if delete_event_ids:
            marks = ",".join("?" for _ in delete_event_ids)
            self._conn.execute(
                f"DELETE FROM memories WHERE event_id IN ({marks})",
                tuple(delete_event_ids),
            )
            self._conn.execute(
                f"DELETE FROM events WHERE event_id IN ({marks})",
                tuple(delete_event_ids),
            )
        # Remove every executable graph for this interrupted day, including a
        # partially-created target-version graph.  Keeping that graph while
        # deleting its progress would leave a ready graph with no cursor and
        # make the next launch ambiguous.
        self._conn.execute("DELETE FROM daily_story_progress WHERE day_index = ?", (day_index,))
        self._conn.execute("DELETE FROM daily_story_graphs WHERE day_index = ?", (day_index,))

        receipts = self._conn.execute("SELECT key, value FROM world_meta")
        stale_keys = [
            (key,) for key, value in receipts if _receipt_matches_day(key, value, day_index)
        ]
        self._conn.executemany("DELETE FROM world_meta WHERE key = ?", stale_keys)
        # A prefetched day has its own graph, but income and phase belong to
        # the shift currently being played.
        if day_index == int(self.get_meta("current_story_day", "1") or 1):
            self.set_meta("player_shift_income", 0)
            self.set_meta("shift_phase", "playing")
        return {
            "day": day_index,
            "old_versions": [str(row["generation_version"]) for row in old_rows],
            "deleted_event_count": len(delete_event_ids),
        }

    def list_daily_story_graphs(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT day_index, generation_version
            FROM daily_story_graphs
            ORDER BY day_index, generation_version
            """
        ).fetchall()
        records: list[dict[str, Any]] = []
        for row in rows:
            record = self.get_daily_story_graph(
                int(row["day_index"]), str(row["generation_version"])
            )
            if record is None:
                raise RuntimeError("daily story graph disappeared while listing")
            records.append(record)
        return records

    def begin_daily_story_graph(
        self,
        day_index: int,
        generation_version: str,
        source_tick: int,
        source_event_ids: Iterable[int],
    ) -> dict[str, Any]:
        event_ids = tuple(source_event_ids)
        if (
            day_index < 1
            or source_tick < 0
            or not generation_version
            or not 1 <= len(event_ids) <= 3
            or len(set(event_ids)) != len(event_ids)
            or any(
                isinstance(event_id, bool)
                or not isinstance(event_id, int)
                or event_id < 1
                for event_id in event_ids
            )
        ):
            raise ValueError("daily story graph generation input was invalid")
        with self.transaction():
            existing = self.get_daily_story_graph(day_index, generation_version)
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO daily_story_graphs(
                        day_index, generation_version, status, source_tick,
                        source_event_ids_json, graph_json, error_code, attempt_count
                    ) VALUES(?, ?, 'generating', ?, ?, NULL, NULL, 1)
                    """,
                    (
                        day_index,
                        generation_version,
                        source_tick,
                        _json_dump(event_ids),
                    ),
                )
            elif existing["status"] != "ready":
                if (
                    existing["source_tick"] != source_tick
                    or existing["source_event_ids"] != event_ids
                ):
                    raise ValueError("daily story graph recovery source changed")
                self._conn.execute(
                    """
                    UPDATE daily_story_graphs
                    SET status = 'generating', graph_json = NULL,
                        error_code = NULL, attempt_count = attempt_count + 1
                    WHERE day_index = ? AND generation_version = ?
                    """,
                    (day_index, generation_version),
                )
        record = self.get_daily_story_graph(day_index, generation_version)
        assert record is not None
        return record

    def complete_daily_story_graph(
        self,
        day_index: int,
        generation_version: str,
        graph: Mapping[str, Any],
    ) -> None:
        from .story_graph import DailyStoryGraph

        validated = DailyStoryGraph.from_dict(graph)
        if (
            validated.day_index != day_index
            or validated.generation_version != generation_version
        ):
            raise ValueError("daily story graph identity did not match its record")
        with self.transaction():
            record = self.get_daily_story_graph(day_index, generation_version)
            if record is None or (
                validated.source_tick != record["source_tick"]
                or validated.source_event_ids != record["source_event_ids"]
            ):
                raise ValueError("daily story graph source did not match its record")
            cursor = self._conn.execute(
                """
                UPDATE daily_story_graphs
                SET status = 'ready', graph_json = ?, error_code = NULL
                WHERE day_index = ? AND generation_version = ?
                  AND status = 'generating'
                """,
                (_json_dump(validated.to_dict()), day_index, generation_version),
            )
            if cursor.rowcount != 1:
                raise ValueError("daily story graph was not generating")
            cursor = self._conn.execute(
                """
                INSERT INTO daily_story_progress(
                    day_index, generation_version, status, current_node_id,
                    committed_branch_count
                ) VALUES(?, ?, 'active', ?, 0)
                ON CONFLICT(day_index, generation_version) DO NOTHING
                """,
                (day_index, generation_version, validated.entry_node_id),
            )

    def fail_daily_story_graph(
        self, day_index: int, generation_version: str, error_code: str
    ) -> None:
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("daily story graph error_code was invalid")
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE daily_story_graphs
                SET status = 'failed', graph_json = NULL, error_code = ?
                WHERE day_index = ? AND generation_version = ?
                  AND status = 'generating'
                """,
                (error_code, day_index, generation_version),
            )
            if cursor.rowcount != 1:
                raise ValueError("daily story graph was not generating")

    def has_completed_daily_story(self, day_index: int) -> bool:
        """Completion belongs to the shift, regardless of dialogue version."""
        return self._conn.execute(
            "SELECT 1 FROM daily_story_progress WHERE day_index = ? AND status = 'completed'",
            (day_index,),
        ).fetchone() is not None

    def get_daily_story_progress(
        self, day_index: int, generation_version: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM daily_story_progress
            WHERE day_index = ? AND generation_version = ?
            """,
            (day_index, generation_version),
        ).fetchone()
        if row is None:
            return None
        return {
            "day_index": int(row["day_index"]),
            "generation_version": str(row["generation_version"]),
            "status": str(row["status"]),
            "current_node_id": row["current_node_id"],
            "committed_branch_count": int(row["committed_branch_count"]),
        }

    def advance_daily_story_cursor(
        self,
        day_index: int,
        generation_version: str,
        expected_node_id: str,
        next_node_id: str | None,
    ) -> None:
        status = "completed" if next_node_id is None else "active"
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE daily_story_progress
                SET status = ?, current_node_id = ?
                WHERE day_index = ? AND generation_version = ?
                  AND status = 'active' AND current_node_id = ?
                """,
                (
                    status,
                    next_node_id,
                    day_index,
                    generation_version,
                    expected_node_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("daily story cursor did not match the expected node")

    def recent_services(self, customer: str, through_day: int) -> tuple[tuple[str, str], ...]:
        """Return at most two real requests and outcomes, newest first, across dialogue modes."""
        rows = self._conn.execute(
            """
            SELECT json_extract(e.payload_json, '$.order.requested_drink_id'), b.category
            FROM events AS e
            JOIN story_branch_commits AS b ON b.service_event_id = e.event_id
            JOIN daily_story_progress AS p USING (day_index, generation_version)
            WHERE e.event_type = 'drink_served' AND e.actor_id = ?
              AND b.day_index <= ? AND p.status = 'completed'
            ORDER BY e.event_id DESC LIMIT 2
            """,
            (customer, through_day),
        )
        return tuple((row[0], row[1]) for row in rows)

    def recent_visit_sources(self, day: int, days: int = 90) -> Iterator[ServedVisit]:
        """Completed visits only, excluding drafts and the shift being prepared."""
        rows = self._conn.execute(
            """
            SELECT b.day_index, drink.actor_id, source.event_type,
                   coalesce(json_extract(drink.payload_json, '$.dialogue_variant'), 0),
                   coalesce(json_extract(drink.payload_json, '$.source_scene_id'), ''), b.category,
                   json_extract(drink.payload_json, '$.result.beverage_id'),
                   json_extract(drink.payload_json, '$.tasting_variant'),
                   json_extract(drink.payload_json, '$.earlier_actions[0]'),
                   json_extract(drink.payload_json, '$.earlier_actions[1]')
            FROM story_branch_commits AS b
            JOIN daily_story_progress AS p USING (day_index, generation_version)
            JOIN events AS drink ON drink.event_id = b.service_event_id
            JOIN events AS source ON source.event_id = json_extract(drink.payload_json, '$.source_event_id')
            WHERE b.day_index >= ? AND b.day_index < ? AND p.status = 'completed'
              AND b.day_index <= CAST((SELECT value FROM world_meta WHERE key = 'last_completed_story_day') AS INTEGER)
            ORDER BY b.day_index, b.service_event_id
            """,
            (day - days, day),
        )
        for row in rows:
            yield ServedVisit(*row[:8], row[8:] if row[8] and row[9] else None)

    def earlier_activities(self, guest: str, tick: int, since: int, event_id: int) -> Iterator[tuple[int, str]]:
        """Only this guest's preceding actions, never messages, targets or amounts."""
        rows = self._conn.execute(
            """SELECT tick, event_type FROM events
               WHERE actor_id = ? AND tick > ? AND tick < ? AND event_id < ?
               ORDER BY tick DESC, event_id DESC""", (guest, since, tick, event_id),
        )
        return ((row[0], row[1]) for row in rows)

    def served_orders(self, day: int) -> dict[str, str]:
        """Map guests to their requested taste, including after a mode switch."""
        rows = self._conn.execute(
            """
            SELECT e.actor_id, json_extract(e.payload_json, '$.order.preference_tags[0]')
            FROM story_branch_commits AS b JOIN events AS e ON e.event_id = b.service_event_id
            WHERE b.day_index = ?
            """,
            (day,),
        )
        return {row[0]: row[1] for row in rows if row[1]}

    def get_story_branch_commit(self, order_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM story_branch_commits WHERE order_id = ?", (order_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_story_result_commit(self, day: int, version: str, node_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """SELECT * FROM story_branch_commits
               WHERE day_index = ? AND generation_version = ? AND result_node_id = ?""",
            (day, version, node_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def record_story_branch_commit(
        self,
        *,
        day_index: int,
        generation_version: str,
        order_id: str,
        arrival_node_id: str,
        result_node_id: str,
        category: str,
        service_event_id: int,
        income_delta: int,
    ) -> None:
        if category not in {"exact", "acceptable", "wrong", "special"}:
            raise ValueError("story branch category was invalid")
        if service_event_id < 1 or income_delta < 0:
            raise ValueError("story branch effects were invalid")
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO story_branch_commits(
                    day_index, generation_version, order_id, arrival_node_id,
                    result_node_id, category, service_event_id, income_delta
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    day_index,
                    generation_version,
                    order_id,
                    arrival_node_id,
                    result_node_id,
                    category,
                    service_event_id,
                    income_delta,
                ),
            )
            cursor = self._conn.execute(
                """
                UPDATE daily_story_progress
                SET committed_branch_count = committed_branch_count + 1
                WHERE day_index = ? AND generation_version = ?
                """,
                (day_index, generation_version),
            )
            if cursor.rowcount != 1:
                raise ValueError("daily story progress was missing for branch commit")

    def list_story_branch_commits(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM story_branch_commits ORDER BY service_event_id")
        return [dict(row) for row in rows]

    def add_agent(self, agent: AgentState) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO agents(
                    agent_id, display_name, location, money, fatigue, mood,
                    daily_wake_minute
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent.agent_id,
                    agent.display_name,
                    agent.location,
                    agent.money,
                    agent.fatigue,
                    agent.mood,
                    agent.daily_wake_minute,
                ),
            )

    @staticmethod
    def _agent_from_row(row: sqlite3.Row) -> AgentState:
        return AgentState(
            agent_id=row["agent_id"],
            display_name=row["display_name"],
            location=row["location"],
            money=int(row["money"]),
            fatigue=float(row["fatigue"]),
            mood=row["mood"],
            daily_wake_minute=int(row["daily_wake_minute"]),
        )

    def get_agent(self, agent_id: str) -> AgentState | None:
        row = self._conn.execute(
            "SELECT * FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        return None if row is None else self._agent_from_row(row)

    def list_agents(self) -> list[AgentState]:
        rows = self._conn.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()
        return [self._agent_from_row(row) for row in rows]

    def update_agent(self, agent: AgentState) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE agents
                SET display_name = ?, location = ?, money = ?, fatigue = ?,
                    mood = ?, daily_wake_minute = ?
                WHERE agent_id = ?
                """,
                (
                    agent.display_name,
                    agent.location,
                    agent.money,
                    agent.fatigue,
                    agent.mood,
                    agent.daily_wake_minute,
                    agent.agent_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"unknown agent: {agent.agent_id}")

    def upsert_relationship(self, relationship: Relationship) -> None:
        if relationship.source_id == relationship.target_id:
            raise ValueError("an agent cannot have a relationship with itself")
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO relationships(
                    source_id, target_id, trust, warmth, debt, last_change_reason
                ) VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, target_id) DO UPDATE SET
                    trust = excluded.trust,
                    warmth = excluded.warmth,
                    debt = excluded.debt,
                    last_change_reason = excluded.last_change_reason
                """,
                (
                    relationship.source_id,
                    relationship.target_id,
                    relationship.trust,
                    relationship.warmth,
                    relationship.debt,
                    relationship.last_change_reason,
                ),
            )

    def get_relationship(self, source_id: str, target_id: str) -> Relationship:
        row = self._conn.execute(
            """
            SELECT * FROM relationships WHERE source_id = ? AND target_id = ?
            """,
            (source_id, target_id),
        ).fetchone()
        if row is None:
            return Relationship(source_id=source_id, target_id=target_id)
        return Relationship(
            source_id=row["source_id"],
            target_id=row["target_id"],
            trust=float(row["trust"]),
            warmth=float(row["warmth"]),
            debt=int(row["debt"]),
            last_change_reason=str(row["last_change_reason"]),
        )

    def list_relationships(self, source_id: str | None = None) -> list[Relationship]:
        if source_id is None:
            rows = self._conn.execute(
                "SELECT * FROM relationships ORDER BY source_id, target_id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM relationships
                WHERE source_id = ? ORDER BY target_id
                """,
                (source_id,),
            ).fetchall()
        return [
            Relationship(
                source_id=row["source_id"],
                target_id=row["target_id"],
                trust=float(row["trust"]),
                warmth=float(row["warmth"]),
                debt=int(row["debt"]),
                last_change_reason=str(row["last_change_reason"]),
            )
            for row in rows
        ]

    def add_goal(self, goal: Goal) -> None:
        with self._write_scope():
            self._conn.execute(
                """
                INSERT INTO goals(
                    goal_id, agent_id, kind, target_id, target_value,
                    priority, status, metadata_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    goal.goal_id,
                    goal.agent_id,
                    goal.kind,
                    goal.target_id,
                    goal.target_value,
                    goal.priority,
                    goal.status.value,
                    _json_dump(goal.metadata),
                ),
            )

    @staticmethod
    def _goal_from_row(row: sqlite3.Row) -> Goal:
        return Goal(
            goal_id=row["goal_id"],
            agent_id=row["agent_id"],
            kind=row["kind"],
            target_id=row["target_id"],
            target_value=float(row["target_value"]),
            priority=float(row["priority"]),
            status=GoalStatus(row["status"]),
            metadata=json.loads(row["metadata_json"]),
        )

    def list_goals(
        self, agent_id: str | None = None, status: GoalStatus | None = None
    ) -> list[Goal]:
        clauses: list[str] = []
        values: list[str] = []
        if agent_id is not None:
            clauses.append("agent_id = ?")
            values.append(agent_id)
        if status is not None:
            clauses.append("status = ?")
            values.append(status.value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM goals{where} ORDER BY goal_id", values
        ).fetchall()
        return [self._goal_from_row(row) for row in rows]

    def set_goal_status(self, goal_id: str, status: GoalStatus) -> None:
        with self._write_scope():
            cursor = self._conn.execute(
                "UPDATE goals SET status = ? WHERE goal_id = ?",
                (status.value, goal_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"unknown goal: {goal_id}")

    def append_event(
        self,
        tick: int,
        event_type: str,
        actor_id: str | None,
        target_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO events(tick, event_type, actor_id, target_id, payload_json)
                VALUES(?, ?, ?, ?, ?)
                """,
                (tick, event_type, actor_id, target_id, _json_dump(payload or {})),
            )
            return int(cursor.lastrowid)

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": int(row["event_id"]),
            "tick": int(row["tick"]),
            "event_type": row["event_type"],
            "actor_id": row["actor_id"],
            "target_id": row["target_id"],
            "payload": json.loads(row["payload_json"]),
        }

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return self._event_from_row(row) if row is not None else None

    def iter_events(
        self, *types: str, newest_first: bool = False, limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream matching records in ledger order without decoding unrelated payloads."""
        sql = "SELECT * FROM events"
        params: tuple[Any, ...] = types
        if types:
            sql += " WHERE event_type IN (" + ",".join("?" for _ in types) + ")"
        sql += " ORDER BY event_id " + ("DESC" if newest_first else "ASC")
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        return (self._event_from_row(row) for row in self._conn.execute(sql, params))

    def list_events(self) -> list[dict[str, Any]]:
        return list(self.iter_events())

    def public_event(self, key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """SELECT * FROM events WHERE event_type = 'public_world_event'
               AND json_extract(payload_json, '$.event_key') = ? ORDER BY event_id LIMIT 1""",
            (key,),
        ).fetchone()
        return self._event_from_row(row) if row is not None else None

    def has_transcript(self, scene_id: str, story_day: int, lines: list[dict[str, str]]) -> bool:
        rows = self._conn.execute(
            """SELECT payload_json FROM events WHERE event_type = 'dialogue_transcript'
               AND json_extract(payload_json, '$.scene_id') = ?""",
            (scene_id,),
        )
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("story_day") == story_day and payload.get("lines") == lines:
                return True
        return False

    def event_counts(self) -> dict[str, int]:
        return dict(self._conn.execute(
            "SELECT event_type, count(*) FROM events GROUP BY event_type ORDER BY event_type"
        ))

    def append_memory(
        self,
        agent_id: str,
        event_id: int,
        importance: float,
        summary: str,
        tags: Iterable[str],
        *,
        source_type: str = "direct",
        confidence: float = 0.8,
        visibility: str = "private",
        canonical_key: str | None = None,
    ) -> int:
        if source_type not in {"direct", "heard", "rumor", "inferred", "legacy"}:
            raise ValueError("unsupported memory source_type")
        if not 0 <= confidence <= 1:
            raise ValueError("memory confidence must be between 0 and 1")
        if visibility not in {"private", "participants", "public"}:
            raise ValueError("unsupported memory visibility")
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO memories(
                    agent_id, event_id, importance, summary, tags_json,
                    source_type, confidence, visibility, archived, canonical_key
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(agent_id, canonical_key)
                    WHERE canonical_key IS NOT NULL AND archived = 0
                DO NOTHING
                """,
                (agent_id, event_id, importance, summary, _json_dump(sorted(tags)),
                 source_type, confidence, visibility, canonical_key),
            )
            if cursor.rowcount == 0:
                existing = self._conn.execute(
                    """
                    SELECT memory_id FROM memories
                    WHERE agent_id = ? AND canonical_key = ? AND archived = 0
                    """,
                    (agent_id, canonical_key),
                ).fetchone()
                if existing is None:
                    raise RuntimeError("canonical memory insert was ignored without an active match")
                return int(existing["memory_id"])
            memory_id = int(cursor.lastrowid)
        emit_timing(
            "memory_appended", memory_id=memory_id, agent_id=agent_id,
            event_id=event_id, source_type=source_type,
            confidence=round(confidence, 3), visibility=visibility,
            importance=round(importance, 3), canonical=bool(canonical_key),
        )
        # Counting uses the active-memory index; the more expensive compaction
        # only runs after the per-character bound is exceeded.
        active_count = int(self._conn.execute(
            "SELECT COUNT(*) AS count FROM memories WHERE agent_id = ? AND archived = 0",
            (agent_id,),
        ).fetchone()["count"])
        if active_count > 260:
            self.compact_memories(agent_id, max_active=240)
        return memory_id

    def list_memories(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        if agent_id is None:
            rows = self._conn.execute(
                "SELECT * FROM memories ORDER BY memory_id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM memories WHERE agent_id = ? ORDER BY memory_id
                """,
                (agent_id,),
            ).fetchall()
        return [
            {
                "memory_id": int(row["memory_id"]),
                "agent_id": row["agent_id"],
                "event_id": int(row["event_id"]),
                "importance": float(row["importance"]),
                "summary": row["summary"],
                "tags": json.loads(row["tags_json"]),
                "source_type": str(row["source_type"]),
                "confidence": float(row["confidence"]),
                "visibility": str(row["visibility"]),
                "archived": bool(row["archived"]),
                "canonical_key": row["canonical_key"],
            }
            for row in rows
        ]

    def retrieve_memories(
        self,
        agent_id: str,
        tick: int,
        *,
        tags: Iterable[str] = (),
        limit: int = 8,
        character_budget: int = 1_200,
    ) -> list[Memory]:
        """Return a deterministic, private and bounded memory context."""

        if limit <= 0 or character_budget <= 0:
            return []
        wanted = set(tags)
        rows = self._conn.execute(
            """
            SELECT m.*, e.tick
            FROM memories AS m
            JOIN events AS e ON e.event_id = m.event_id
            WHERE m.agent_id = ? AND e.tick <= ? AND m.archived = 0
            ORDER BY m.memory_id
            """,
            (agent_id, tick),
        ).fetchall()
        scored: list[tuple[float, int, sqlite3.Row, tuple[str, ...]]] = []
        for row in rows:
            memory_tags = _memory_tags(row["tags_json"])
            age_days = max(0.0, (tick - int(row["tick"])) / 1_440)
            recency = 1.0 / (1.0 + age_days)
            relevance = len(wanted.intersection(memory_tags))
            confidence = float(row["confidence"])
            source_weight = {"direct": 1.0, "heard": 0.9, "rumor": 0.65, "inferred": 0.55, "legacy": 0.7}.get(
                str(row["source_type"]), 0.7
            )
            unresolved = int(bool({"promise", "commitment", "unresolved", "follow_up"}.intersection(memory_tags)))
            score = float(row["importance"]) * 2.0 + recency + relevance + confidence * source_weight + unresolved * 0.75
            scored.append((score, int(row["memory_id"]), row, memory_tags))
        scored.sort(key=lambda item: (-item[0], -item[1]))

        selected: list[Memory] = []
        used = 0
        for _, _, row, memory_tags in scored:
            summary = str(row["summary"])
            row_confidence = float(row["confidence"])
            if selected and used + len(summary) > character_budget:
                continue
            if not selected and len(summary) > character_budget:
                summary = summary[:character_budget]
            selected.append(
                Memory(
                    memory_id=int(row["memory_id"]),
                    event_id=int(row["event_id"]),
                    tick=int(row["tick"]),
                    importance=float(row["importance"]),
                    summary=summary,
                    tags=memory_tags,
                    source_type=str(row["source_type"]),
                    confidence=row_confidence,
                    visibility=str(row["visibility"]),
                    archived=bool(row["archived"]),
                    canonical_key=row["canonical_key"],
                )
            )
            used += len(summary)
            if len(selected) >= limit:
                break
        emit_timing(
            "memory_retrieval_selected", agent_id=agent_id, tick=tick,
            requested_tags=sorted(wanted), selected_ids=[item.memory_id for item in selected],
            selected_count=len(selected), character_budget=character_budget,
        )
        return selected

    def compact_memories(self, agent_id: str | None = None, *, max_active: int = 240) -> dict[str, int]:
        """Archive duplicate and low-value recollections, retaining key facts."""
        if max_active < 1:
            raise ValueError("max_active must be positive")
        # Important memories can outgrow the soft limit. Once they fill it, no
        # comparison with their full text can change which ordinary memories fit.
        scope = " AND agent_id = ?" if agent_id is not None else ""
        owners = self._conn.execute(
            f"""SELECT agent_id, count(*), sum(importance >= 0.7) FROM memories
                WHERE archived = 0{scope} GROUP BY agent_id""", (agent_id,) if scope else (),
        ).fetchall()
        protected = {"promise", "commitment", "unresolved", "milestone"}
        archive = []
        for owner, total, important in owners:
            if total == important:
                continue
            candidates = []
            seen = set()
            ordinary = " AND importance < 0.7" if important >= max_active else ""
            rows = self._conn.execute(
                f"""SELECT memory_id, importance, summary, tags_json FROM memories
                    WHERE agent_id = ? AND archived = 0{ordinary}
                    ORDER BY importance DESC, memory_id""", (owner,),
            )
            remaining = total
            for key, weight, summary, tags in rows:
                text = summary.strip().casefold()
                if weight < 0.7 and protected.isdisjoint(_memory_tags(tags)):
                    if text in seen:
                        archive.append(key)
                        remaining -= 1
                        continue
                    candidates.append(key)
                seen.add(text)
            archive.extend(candidates[:max(0, remaining - max_active)])
        if archive:
            with self._write_scope():
                self._conn.executemany("UPDATE memories SET archived = 1 WHERE memory_id = ?", ((k,) for k in archive))
        result = {"archived_count": len(archive), "remaining_count": sum(row[1] for row in owners) - len(archive)}
        emit_timing("memory_compacted", agent_id=agent_id or "*", **result, max_active=max_active)
        return result

    @staticmethod
    def _invitation_from_row(row: sqlite3.Row) -> Invitation:
        return Invitation(
            invitation_id=int(row["invitation_id"]),
            inviter_id=row["inviter_id"],
            invitee_id=row["invitee_id"],
            location=row["location"],
            proposed_tick=int(row["proposed_tick"]),
            status=row["status"],
            created_event_id=int(row["created_event_id"]),
        )

    def add_invitation(
        self,
        inviter_id: str,
        invitee_id: str,
        location: str,
        proposed_tick: int,
        created_event_id: int,
    ) -> int:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO invitations(
                    inviter_id, invitee_id, location, proposed_tick, status,
                    created_event_id
                ) VALUES(?, ?, ?, ?, 'pending', ?)
                """,
                (inviter_id, invitee_id, location, proposed_tick, created_event_id),
            )
            return int(cursor.lastrowid)

    def get_invitation(self, invitation_id: int) -> Invitation | None:
        row = self._conn.execute(
            "SELECT * FROM invitations WHERE invitation_id = ?", (invitation_id,)
        ).fetchone()
        return None if row is None else self._invitation_from_row(row)

    def list_invitations(
        self, agent_id: str | None = None, status: str | None = None
    ) -> list[Invitation]:
        clauses: list[str] = []
        values: list[object] = []
        if agent_id is not None:
            clauses.append("(inviter_id = ? OR invitee_id = ?)")
            values.extend((agent_id, agent_id))
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM invitations{where} ORDER BY invitation_id", values
        ).fetchall()
        return [self._invitation_from_row(row) for row in rows]

    def set_invitation_status(self, invitation_id: int, status: str) -> None:
        if status not in {"accepted", "declined"}:
            raise ValueError("invalid resolved invitation status")
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE invitations SET status = ?
                WHERE invitation_id = ? AND status = 'pending'
                """,
                (status, invitation_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"unknown or resolved invitation: {invitation_id}")

    @staticmethod
    def _commitment_from_row(row: sqlite3.Row) -> Commitment:
        return Commitment(
            commitment_id=int(row["commitment_id"]),
            actor_id=row["actor_id"],
            target_id=row["target_id"],
            due_tick=int(row["due_tick"]),
            status=row["status"],
            created_event_id=int(row["created_event_id"]),
            resolved_event_id=(
                None
                if row["resolved_event_id"] is None
                else int(row["resolved_event_id"])
            ),
        )

    def add_commitment(
        self,
        actor_id: str,
        target_id: str,
        due_tick: int,
        created_event_id: int,
    ) -> int:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO commitments(
                    actor_id, target_id, due_tick, status, created_event_id
                ) VALUES(?, ?, ?, 'pending', ?)
                """,
                (actor_id, target_id, due_tick, created_event_id),
            )
            return int(cursor.lastrowid)

    def list_commitments(
        self, agent_id: str | None = None, status: str | None = None
    ) -> list[Commitment]:
        clauses: list[str] = []
        values: list[object] = []
        if agent_id is not None:
            clauses.append("(actor_id = ? OR target_id = ?)")
            values.extend((agent_id, agent_id))
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM commitments{where} ORDER BY commitment_id", values
        ).fetchall()
        return [self._commitment_from_row(row) for row in rows]

    def resolve_commitment(
        self, commitment_id: int, status: str, event_id: int
    ) -> None:
        if status not in {"fulfilled", "broken"}:
            raise ValueError("invalid resolved commitment status")
        with self._write_scope():
            cursor = self._conn.execute(
                """
                UPDATE commitments SET status = ?, resolved_event_id = ?
                WHERE commitment_id = ? AND status = 'pending'
                """,
                (status, event_id, commitment_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"unknown or resolved commitment: {commitment_id}")

    @staticmethod
    def _story_arc_from_row(row: sqlite3.Row) -> StoryArc:
        return StoryArc(
            arc_id=int(row["arc_id"]),
            owner_id=row["owner_id"],
            target_id=row["target_id"],
            kind=row["kind"],
            status=row["status"],
            progress=int(row["progress"]),
            required_progress=int(row["required_progress"]),
            created_tick=int(row["created_tick"]),
            resolved_tick=(
                None if row["resolved_tick"] is None else int(row["resolved_tick"])
            ),
        )

    def add_story_arc(
        self,
        owner_id: str,
        target_id: str | None,
        kind: str,
        created_tick: int,
        *,
        required_progress: int = 3,
    ) -> int:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO story_arcs(
                    owner_id, target_id, kind, status, progress,
                    required_progress, created_tick
                ) VALUES(?, ?, ?, 'active', 0, ?, ?)
                """,
                (owner_id, target_id, kind, required_progress, created_tick),
            )
            return int(cursor.lastrowid)

    def list_story_arcs(
        self, owner_id: str | None = None, status: str | None = None
    ) -> list[StoryArc]:
        clauses: list[str] = []
        values: list[object] = []
        if owner_id is not None:
            clauses.append("owner_id = ?")
            values.append(owner_id)
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM story_arcs{where} ORDER BY arc_id", values
        ).fetchall()
        return [self._story_arc_from_row(row) for row in rows]

    def advance_story_arcs(
        self, owner_id: str, target_id: str | None, tick: int
    ) -> list[StoryArc]:
        resolved: list[StoryArc] = []
        with self._write_scope():
            rows = self._conn.execute(
                """
                SELECT * FROM story_arcs
                WHERE owner_id = ? AND status = 'active'
                  AND (target_id IS NULL OR target_id = ?)
                ORDER BY arc_id
                """,
                (owner_id, target_id),
            ).fetchall()
            for row in rows:
                progress = int(row["progress"]) + 1
                status = (
                    "resolved"
                    if progress >= int(row["required_progress"])
                    else "active"
                )
                self._conn.execute(
                    """
                    UPDATE story_arcs
                    SET progress = ?, status = ?, resolved_tick = ?
                    WHERE arc_id = ?
                    """,
                    (
                        progress,
                        status,
                        tick if status == "resolved" else None,
                        row["arc_id"],
                    ),
                )
                if status == "resolved":
                    updated = self._conn.execute(
                        "SELECT * FROM story_arcs WHERE arc_id = ?", (row["arc_id"],)
                    ).fetchone()
                    resolved.append(self._story_arc_from_row(updated))
        return resolved

    def schedule_event(
        self,
        tick: int,
        event_type: str,
        actor_id: str | None,
        payload: dict[str, Any] | None = None,
    ) -> int:
        with self._write_scope():
            cursor = self._conn.execute(
                """
                INSERT INTO scheduled_events(tick, event_type, actor_id, payload_json)
                VALUES(?, ?, ?, ?)
                """,
                (tick, event_type, actor_id, _json_dump(payload or {})),
            )
            return int(cursor.lastrowid)

    def align_overdue_schedule(self, interval: int) -> None:
        """Older shifts moved only the clock. Keep one next turn and every one-off."""
        now = self.current_tick
        rows = self._conn.execute(
            "SELECT schedule_id, tick, event_type FROM scheduled_events WHERE tick < ?", (now,),
        ).fetchall()
        if rows:
            with self._write_scope():
                self._conn.executemany(
                    "UPDATE scheduled_events SET tick = ? WHERE schedule_id = ?",
                    ((now + (tick - now) % interval if kind == "agent_turn" else now, key)
                     for key, tick, kind in rows),
                )

    def scheduled_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM scheduled_events"
        ).fetchone()
        return int(row["count"])

    def pop_next_scheduled(self, max_tick: int) -> ScheduledEvent | None:
        with self._write_scope():
            row = self._conn.execute(
                """
                SELECT * FROM scheduled_events
                WHERE tick <= ?
                ORDER BY tick, schedule_id
                LIMIT 1
                """,
                (max_tick,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "DELETE FROM scheduled_events WHERE schedule_id = ?",
                (row["schedule_id"],),
            )
        return ScheduledEvent(
            schedule_id=int(row["schedule_id"]),
            tick=int(row["tick"]),
            event_type=row["event_type"],
            actor_id=row["actor_id"],
            payload=json.loads(row["payload_json"]),
        )

    def dump_state(self) -> dict[str, Any]:
        return {
            "current_tick": self.current_tick,
            "daily_story_graphs": self.list_daily_story_graphs(),
            "daily_story_progress": [
                progress
                for graph in self.list_daily_story_graphs()
                if (
                    progress := self.get_daily_story_progress(
                        graph["day_index"], graph["generation_version"]
                    )
                )
                is not None
            ],
            "story_branch_commits": self.list_story_branch_commits(),
            "agents": [
                {
                    "agent_id": agent.agent_id,
                    "display_name": agent.display_name,
                    "location": agent.location,
                    "money": agent.money,
                    "fatigue": round(agent.fatigue, 6),
                    "mood": agent.mood,
                    "daily_wake_minute": agent.daily_wake_minute,
                }
                for agent in self.list_agents()
            ],
            "relationships": [
                {
                    "source_id": rel.source_id,
                    "target_id": rel.target_id,
                    "trust": round(rel.trust, 6),
                    "warmth": round(rel.warmth, 6),
                    "debt": rel.debt,
                }
                for rel in self.list_relationships()
            ],
            "goals": [
                {
                    "goal_id": goal.goal_id,
                    "agent_id": goal.agent_id,
                    "kind": goal.kind,
                    "target_id": goal.target_id,
                    "target_value": goal.target_value,
                    "priority": goal.priority,
                    "status": goal.status.value,
                    "metadata": goal.metadata,
                }
                for goal in self.list_goals()
            ],
            "invitations": [
                {
                    "invitation_id": invitation.invitation_id,
                    "inviter_id": invitation.inviter_id,
                    "invitee_id": invitation.invitee_id,
                    "location": invitation.location,
                    "proposed_tick": invitation.proposed_tick,
                    "status": invitation.status,
                    "created_event_id": invitation.created_event_id,
                }
                for invitation in self.list_invitations()
            ],
            "commitments": [
                {
                    "commitment_id": commitment.commitment_id,
                    "actor_id": commitment.actor_id,
                    "target_id": commitment.target_id,
                    "due_tick": commitment.due_tick,
                    "status": commitment.status,
                    "created_event_id": commitment.created_event_id,
                    "resolved_event_id": commitment.resolved_event_id,
                }
                for commitment in self.list_commitments()
            ],
            "story_arcs": [
                {
                    "arc_id": arc.arc_id,
                    "owner_id": arc.owner_id,
                    "target_id": arc.target_id,
                    "kind": arc.kind,
                    "status": arc.status,
                    "progress": arc.progress,
                    "required_progress": arc.required_progress,
                    "created_tick": arc.created_tick,
                    "resolved_tick": arc.resolved_tick,
                }
                for arc in self.list_story_arcs()
            ],
        }
