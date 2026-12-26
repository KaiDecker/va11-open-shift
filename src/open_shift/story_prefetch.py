"""One background story build per day, with bounded waits and durable status."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .diagnostics import emit_timing, monotonic_seconds
from .store import WorldStore
from .story_graph import DailyStoryGraph


class StoryPrefetch:
    def __init__(
        self, path: Path, version: str, report_error: Callable[[str, Exception], None],
    ) -> None:
        self._path = path
        self._version = version
        self._report_error = report_error
        self._lock = threading.Lock()
        self._workers: dict[int, threading.Thread] = {}

    def start(self, day: int, prepare: Callable[[int], DailyStoryGraph]) -> None:
        with self._lock:
            if day in self._workers:
                return
            worker = threading.Thread(
                target=self._run, args=(day, prepare), name=f"open-shift-story-day-{day}", daemon=True,
            )
            self._workers[day] = worker
            emit_timing("background_generation_start", day=day)
            try:
                worker.start()
            except RuntimeError:
                del self._workers[day]
                raise

    def _record(self, day: int, status: str, **fields: Any) -> None:
        key = f"background_generation:{day}"
        try:
            with WorldStore(self._path) as store, store.transaction():
                previous = store.meta_record(key)
                if status == "timeout":
                    # A worker may have finished just after join() returned.
                    if previous.get("status") in {"ready", "fallback", "error", "timeout"}:
                        return
                    fields["timeout_observed"] = True
                elif previous.get("timeout_observed") or previous.get("status") == "timeout":
                    fields["timeout_observed"] = True
                store.set_meta_record(key, day=day, status=status, generation_version=self._version, **fields)
        except Exception as exc:
            self._report_error("background generation receipt", exc)
            return
        if status == "timeout":
            emit_timing("background_generation_cancel", day=day, reason="wait_timeout", force_cancelled=False)

    def _run(self, day: int, prepare: Callable[[int], DailyStoryGraph]) -> None:
        started = monotonic_seconds()
        try:
            self._record(day, "running")
            fields: dict[str, Any]
            try:
                graph = prepare(day)
                with WorldStore(self._path) as store:
                    attempt = store.meta_record(f"llm_public_event_attempt:{day}")
                status = "fallback" if attempt.get("status") == "fallback" else "ready"
                fields = {"node_count": len(graph.nodes)}
            except Exception as exc:
                status = "error"
                fields = {"error_type": type(exc).__name__}
                self._report_error("background daily story generation", exc)
            fields["elapsed_ms"] = round((monotonic_seconds() - started) * 1000)
            self._record(day, status, **fields)
            emit_timing(f"background_generation_{status}", day=day, **fields)
        finally:
            with self._lock:
                del self._workers[day]

    def wait(self, timeout_seconds: float) -> None:
        """The timeout only bounds the wait. A running request may still finish."""
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be non-negative")
        deadline = monotonic_seconds() + timeout_seconds
        with self._lock:
            workers = tuple(self._workers.items())
        for day, worker in workers:
            worker.join(max(0.0, deadline - monotonic_seconds()))
            if worker.is_alive():
                self._record(day, "timeout", timeout_seconds=timeout_seconds)
