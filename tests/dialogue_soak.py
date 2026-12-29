"""Opt-in local dialogue audit. Always play into a fresh temporary world."""

import argparse
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from statistics import median

from open_shift.local_dialogue import _TASTES
from open_shift.scene_history import issued_scene
from open_shift.store import WorldStore
from open_shift.world_bridge import WorldSceneService
from test_story_graph import DailyStoryGraphTests


_DETAILS = re.compile("[A-Za-z][A-Za-z ]*|" + "|".join(map(re.escape, _TASTES.values())))


def samples(store: WorldStore, days: int):
    for day in range(1, days + 1):
        opening = store.meta_record(f"dialogue_transcript:pre_opening_day_{day}_local")
        yield "opening", day, tuple(line["text"] for line in opening["lines"])
    for v in store.recent_visit_sources(days + 1, days):
        scene, _ = issued_scene(store, v.scene_id)
        card = scene.order.display_text
        arrival = [line.text for line in scene.lines]
        arrival[0] = arrival[0].removesuffix(card)
        receipt = store.meta_record("bridge_order:" + scene.order.order_id)
        result = [line["text"] for line in receipt["scene"]["lines"]]
        yield "visit", v.day, (v.guest, *arrival, card, *result)
        follow, goodbye = result[-2:]
        if len(result) == 2:
            # Jill names the drink and carries on. Keep the question in the story.
            follow = follow.removeprefix(receipt["result"]["beverage_name"] + "。")
        else:
            yield "tasting", v.day, (v.guest, result[0])
            yield "without name", v.day, (v.guest, re.sub(r"[A-Za-z][A-Za-z ]*", "_", result[0]))
            yield "tasting form", v.day, (v.guest, _DETAILS.sub("_", result[0]))
        yield "story", v.day, (v.guest, *arrival, follow, goodbye)
        yield "first line", v.day, (v.guest, arrival[0])
        yield "departure", v.day, (v.guest, result[-1])


def report(store: WorldStore, days: int):
    last, gaps = defaultdict(dict), defaultdict(list)
    for label, day, key in samples(store, days):
        if key in last[label]:
            gaps[label].append(day - last[label][key])
        last[label][key] = day
    if len(last["visit"]) + len(gaps["visit"]) != 3 * days:
        raise ValueError("incomplete visit history")
    print("sample         total unique repeats  <=7d <=30d median gap")
    for label, keys in last.items():
        ages = gaps[label]
        print(f"{label:13} {len(keys) + len(ages):6} {len(keys):6} {len(ages):7} {sum(g <= 7 for g in ages):5}"
              f" {sum(g <= 30 for g in ages):5} {median(ages) if ages else '-':>10}")


def run(days: int, seed: int):
    case = DailyStoryGraphTests()
    income = 0
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "world.sqlite3"
        for day in range(1, days + 1):
            bar = WorldSceneService(path, daily_story_mode=True, experience_mode="local", seed=seed)
            settlement, total = case._play_to_settlement(bar, day)
            bar.ack_scene(case._ack(settlement.scene_id, f"close-{day}", "continued_in_bar"))
            income += total
        with WorldStore(path) as store:
            counts = store.event_counts()
            case.assertEqual(counts["player_shift_completed"], days)
            case.assertEqual(counts["drink_served"], days * 3)
            print(f"{days} days, seed {seed}, {days * 3} orders, income {income}")
            report(store, days)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    run(args.days, args.seed)
