"""Build and validate bar conversations without owning world state or income."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, cast

from . import local_dialogue, narrative
from .bridge import SPEAKER_PORTRAITS, SceneLine, ScenePackage
from .dialogue import (
    DialogueTurnContext,
    DialogueUtterance,
    PlayerDialogueTurnContext,
    SceneDirection,
    validate_dialogue_output,
    validate_player_dialogue_output,
)
from .drinks import DrinkOrder, ServiceCategory, ServiceResult, order_for_customer
from .engine import SimulationEngine
from .models import DecisionContext
from .providers import DialogueProvider, ModelProvider


def validate_dialogue_scene_flow(
    scene: ScenePackage,
    *,
    scene_type: str,
    customer_id: str | None = None,
) -> ScenePackage:
    """Enforce the small speaker/beat contracts used by vanilla-like scenes."""

    speakers = [line.speaker_id for line in scene.lines]
    if any(line.speaker_id is None for line in scene.lines):
        raise ValueError("dialogue scene contained an environment line")
    if scene_type == "pre_opening":
        if (
            customer_id is not None
            or scene.order is not None
            or speakers != ["dana", "jill", "dana", "jill"]
        ):
            raise ValueError("pre-opening dialogue structure was invalid")
    elif scene_type == "arrival_order":
        expected = [customer_id, "jill", customer_id, "jill", customer_id, "jill"]
        if scene.order is None or customer_id is None or speakers != expected:
            raise ValueError("arrival dialogue structure was invalid")
        if scene.lines[-2].speaker_id != customer_id or scene.lines[-2].text != scene.order.display_text:
            raise ValueError("arrival dialogue did not place the order as a beat")
    elif scene_type == "service_reaction":
        expected = [customer_id, "jill", customer_id, customer_id]
        if scene.order is not None or customer_id is None or speakers != expected:
            raise ValueError("reaction dialogue structure was invalid")
        if not scene.lines[-1].text.startswith("我先走了"):
            raise ValueError("reaction dialogue closing beat was invalid")
    else:
        raise ValueError("dialogue scene type was invalid")
    return scene


def event_anchor_terms(event_topic: str) -> tuple[str, ...]:
    """Return concrete two-character terms usable as dialogue anchors."""

    terms: list[str] = []
    current = ""
    def add_run(value: str) -> None:
        # Short n-grams let a natural paraphrase keep an anchor without
        # requiring the provider to repeat the whole premise verbatim.
        for size in (4, 3, 2):
            terms.extend(value[index : index + size] for index in range(len(value) - size + 1))

    for character in event_topic:
        if "\u4e00" <= character <= "\u9fff":
            current += character
            continue
        if len(current) >= 2:
            add_run(current)
        current = ""
    if len(current) >= 2:
        add_run(current)
    ignored = {
        "具体",
        "事情",
        "安排",
        "影响",
        "今晚",
        "正在",
        "来到",
        "酒吧",
        "城市",
        "顾客",
        "角色",
        "需要",
        "必须",
        "这件",
        "一个",
        "不能",
        "今晚",
        "个人",
        "具体",
    }
    return tuple(dict.fromkeys(term for term in terms if term not in ignored))


def scene_mentions_event(scene: ScenePackage, event_topic: str) -> bool:
    terms = event_anchor_terms(event_topic)
    if not terms:
        return True
    text = "".join(line.text for line in scene.lines)
    return any(term in text for term in terms)


def local_pre_opening_scene(day_index: int) -> ScenePackage:
    return validate_dialogue_scene_flow(
        local_dialogue.opening(day_index), scene_type="pre_opening"
    )


def scene_direction(
    scene_type: str,
    beat: str,
    topic: str,
    *,
    relationship_tone: str = "熟人之间接话直接，保留各自的脾气和距离",
    unresolved_threads: tuple[str, ...] = (),
    avoid_patterns: tuple[str, ...] = (),
    shift_phase: str | None = None,
    music_policy: str | None = None,
    break_save: str | None = None,
    event_topic: str | None = None,
    personal_stake: str | None = None,
    unresolved_question: str | None = None,
) -> SceneDirection:
    from .lore import scene_direction_metadata, scene_direction_rules

    metadata = scene_direction_metadata(scene_type)
    if shift_phase is not None:
        phase_metadata = scene_direction_metadata(shift_phase)
        metadata = {
            "shift_phase": shift_phase,
            "music_policy": music_policy or phase_metadata["music_policy"],
            "break_save": break_save or phase_metadata["break_save"],
        }

    return SceneDirection(
        scene_type,
        beat,
        topic[:240],
        relationship_tone,
        unresolved_threads,
        avoid_patterns
        or (
            "欢迎光临",
            "请稍等",
            "我先找个位置坐",
            "吧台一直在这儿",
            "音乐不错",
            "今晚应该会更热闹",
        ),
        scene_direction_rules(scene_type),
        shift_phase or metadata["shift_phase"],
        music_policy or metadata["music_policy"],
        break_save or metadata["break_save"],
        event_topic or topic,
        personal_stake or relationship_tone,
        unresolved_question or (unresolved_threads[0] if unresolved_threads else topic),
    )


def fallback_scene(
    event: Mapping[str, Any],
    display_names: Mapping[str, str],
    current_tick: int,
    *,
    order: DrinkOrder | None = None,
    scene_id: str | None = None,
    event_topic: str | None = None,
    perspective: narrative.NarrativePerspective | None = None,
) -> ScenePackage:
    event_id = int(event["event_id"])
    participants = narrative.participants(event)
    customer = narrative.customer(participants)
    order = order or order_for_customer(customer, event_id)
    perspective = perspective or (
        narrative.perspective_for_event(event, display_names, current_tick)
        if event_topic is None
        else None
    )
    topic = (
        perspective.short_topic
        if perspective is not None
        else narrative.short_event_topic(event_topic)
    )
    event_opening = (
        perspective.event_topic
        if perspective is not None
        else (
            f"我过来时也听见有人提到{topic}。"
            if event_topic
            else "刚才路上听到点事，我想找个人聊聊。"
        )
    )
    event_opening = narrative.short_event_topic(event_opening, 72)
    reply = arrival_jill_line(customer, topic)
    if event.get("event_type") in narrative.LIFE_TOPICS and event.get("actor_id") == customer:
        reply = narrative.LIFE_TOPICS[event["event_type"]][1]
    lines = (
        SceneLine(
            "fallback_1",
            customer,
            SPEAKER_PORTRAITS[customer],
            "neutral",
            event_opening,
        ),
        SceneLine(
            "fallback_2",
            "jill",
            None,
            "neutral",
            reply,
        ),
        SceneLine(
            "fallback_3",
            customer,
            SPEAKER_PORTRAITS[customer],
            "neutral",
            order.display_text,
        ),
    )
    return ScenePackage(scene_id or f"world_event_{event_id}", lines, order=order)


def arrival_jill_line(customer: str, topic: str) -> str:
    """Give Jill a character-specific first response to the customer's problem."""

    lines = {
        "alma": "路线又改了？先点杯喝的，别急着替明天发愁。",
        "sei": "人一多，原来的路就不保险了。先喝点什么？",
        "dorothy": "约见被积水拖住了？先来杯，别站着跟天气较劲。",
        "stella": "听起来不像一句抱怨就能解决。先喝点什么？",
        "dana": "又有安排卡在一起了？先坐下，把话说清楚。",
    }
    return lines.get(customer, f"{topic}先放一放。你想喝点什么？")


def result_closing(result: ServiceResult) -> str:
    return {
        ServiceCategory.EXACT: "嗯，就是这个。",
        ServiceCategory.ACCEPTABLE: "不是原来那杯，不过这个也不错。",
        ServiceCategory.WRONG: "……Jill，这杯好像不太对。",
        ServiceCategory.SPECIAL: "这个分量很有诚意。",
    }[result.category]


def result_premise(
    order: DrinkOrder,
    result: ServiceResult,
    event_topic: str | None = None,
    personal_stake: str | None = None,
    unresolved_question: str | None = None,
) -> str:
    meanings = {
        ServiceCategory.EXACT: "Jill准确完成了点单",
        ServiceCategory.ACCEPTABLE: "Jill做的不是原点单，但符合顾客公开偏好",
        ServiceCategory.WRONG: "Jill端出的饮品没有满足点单",
        ServiceCategory.SPECIAL: "Jill准确完成点单并做成了加大杯",
    }
    topic = event_topic or "刚才谈到的那件具体事情"
    stake = personal_stake or "这件事对顾客今晚的选择有影响"
    question = unresolved_question or "这件事还没有结论"
    premise = (
        f"吧台上的{result.beverage_name}只是对话中的短暂停顿；{topic}。"
        f"{stake}。服务事实是：{meanings[result.category]}。"
        f"饮品反应要简短，回到尚未解决的问题：{question}。"
    )
    # StoryGraphNode topics are deliberately bounded. Keep the beginning
    # of the concrete premise (including the service fact) while avoiding
    # provider/event text overrunning the graph schema.
    return " ".join(premise.split())[:240].rstrip()


# Graphs persist the spoken topic. Only use the matching follow-up for known lines.
_LIFE_QUESTIONS = {line: question for line, _, question in narrative.LIFE_TOPICS.values()}


def fallback_reaction(
    order: DrinkOrder,
    result: ServiceResult,
    service_event_id: int,
    *,
    scene_id: str | None = None,
    event_topic: str | None = None,
    personal_stake: str | None = None,
    unresolved_question: str | None = None,
) -> ScenePackage:
    # Fallbacks are user-visible dialogue too. Keep a concise topic and
    # an actual choice instead of repeating the complete event premise.
    topic = fallback_topic_label(
        order.customer_id, event_topic, unresolved_question
    )
    decision = fallback_decision_prompt(
        order.customer_id, topic, personal_stake, unresolved_question
    )
    opening = {
        ServiceCategory.EXACT: f"这杯{result.beverage_name}正合适。",
        ServiceCategory.ACCEPTABLE: f"{result.beverage_name}？和我点的不一样，不过可以试试。",
        ServiceCategory.WRONG: local_dialogue.wrong_drink_line(order, result),
        ServiceCategory.SPECIAL: f"加大杯的{result.beverage_name}？今天这么大方？",
    }[result.category]
    jill_prefix = {
        ServiceCategory.EXACT: "那就好。",
        ServiceCategory.ACCEPTABLE: "先喝一口。",
        ServiceCategory.WRONG: "抱歉，这杯不收钱。",
        ServiceCategory.SPECIAL: "杯子大了。",
    }[result.category]
    jill_line = f"{jill_prefix}{decision}"
    closing = fallback_departure(
        order.customer_id, topic, personal_stake, service_event_id
    )
    lines = (
        SceneLine(
            "fallback_1",
            order.customer_id,
            SPEAKER_PORTRAITS[order.customer_id],
            "neutral",
            opening,
        ),
        SceneLine("fallback_2", "jill", None, "neutral", jill_line),
        SceneLine(
            "fallback_3",
            order.customer_id,
            SPEAKER_PORTRAITS[order.customer_id],
            "neutral",
            closing,
        ),
    )
    return ScenePackage(scene_id or f"order_result_{service_event_id}", lines)


def fallback_topic_label(
    customer: str, event_topic: str | None, unresolved_question: str | None
) -> str:
    """Reduce an event premise to the noun phrase people actually say."""

    if event_topic in _LIFE_QUESTIONS:
        return event_topic
    source = f"{event_topic or ''} {unresolved_question or ''}"
    if customer == "alma":
        if "客户" in source or "路线" in source or "交通" in source:
            return "明早见客户的安排"
        return "明早的安排"
    if customer == "sei":
        if "接人" in source or "护送" in source or "人流" in source or "路线" in source:
            return "明晚那条接人路线"
        return "明晚的安排"
    if customer == "dorothy":
        if "积水" in source or "约见" in source or "见面" in source:
            return "那场被积水耽误的约见"
        return "那场约见"
    if customer == "stella":
        return "刚才那件事"
    if customer == "dana":
        return "今晚的安排"
    return narrative.short_event_topic(event_topic or unresolved_question)


def fallback_decision_prompt(
    customer: str,
    topic: str,
    personal_stake: str | None,
    unresolved_question: str | None,
) -> str:
    """Phrase the unresolved choice without echoing the full premise."""

    if topic in _LIFE_QUESTIONS:
        return _LIFE_QUESTIONS[topic]
    source = f"{personal_stake or ''} {unresolved_question or ''}"
    if customer == "alma":
        if "客户" in source or "路线" in source or "交通" in source:
            return f"{topic}，你准备绕过去，还是把见面改天？"
        return f"{topic}，你打算怎么安排？"
    if customer == "sei":
        if "路线" in source or "护送" in source or "人流" in source:
            return f"{topic}要换路，还是早点出发？"
        return f"{topic}，你准备怎么处理？"
    if customer == "dorothy":
        if "约见" in source or "见面" in source or "时间" in source:
            return f"{topic}还照原来的时间吗？"
        return f"{topic}，你想好下一步了吗？"
    return f"{topic}，你准备怎么处理？"


def fallback_departure(
    customer: str, topic: str, personal_stake: str | None,
    event_id: int = 0,
) -> str:
    """End the beat with a short, character-specific departure.

    The event id is part of the durable scene identity, so selecting among
    a few equivalent closers is deterministic while preventing every day
    from ending with the same stock sentence.
    """

    variants = {
        "alma": (
            "我先走了，明早的安排我再算一遍。",
            "我先走了，明早的路线我回去再捋捋。",
            "我先走了，见面的事我今晚再确认。",
        ),
        "sei": (
            "我先走了，今晚把路线重新排一下。",
            "我先走了，接人的时间我再核对一遍。",
            "我先走了，明早出发前我还得想想。",
        ),
        "dorothy": (
            "我先走了，约见的时间我再确认一下。",
            "我先走了，等对方回信再决定。",
            "我先走了，这个约见我得重新排时间。",
        ),
        "stella": (
            "我先走了，这件事我回去再想想。",
            "我先走了，明天再看要不要开口。",
            "我先走了，今晚先把这件事捋清楚。",
        ),
        "dana": (
            "我先走了，今晚的安排我回去再想想。",
            "我先走了，剩下的事明天再处理。",
            "我先走了，回去把时间重新排一下。",
        ),
    }
    choices = variants.get(customer, variants["dana"])
    if topic in _LIFE_QUESTIONS:
        choices = ("我先走了，Jill。下次来再告诉你。", "我先走了。谢谢你听我唠叨。", "我先走了，路上再想想。")
    return choices[event_id % len(choices)]


def dialogue_memory_hint(
    context: Any,
    *,
    max_items: int = 3,
    max_chars: int = 360,
) -> str:
    """Format a small private-memory cue for one character's prompt.

    Memories are already retrieved by ``SimulationEngine`` with the
    character's visibility and time bounds.  This helper only formats
    those records; it never broadens access or changes authoritative
    state.  Keeping the hint bounded prevents old dialogue from crowding
    out the current event and order.
    """

    memories = getattr(context, "memories", ())
    if not memories:
        return ""
    parts: list[str] = []
    for memory in memories[:max_items]:
        summary = " ".join(str(getattr(memory, "summary", "")).split()).strip()
        if not summary:
            continue
        source = str(getattr(memory, "source_type", "direct"))
        qualifier = {
            "direct": "我亲自经历过",
            "heard": "我听人提过",
            "rumor": "我听过传闻",
            "inferred": "我自己推断过",
            "legacy": "我记得以前发生过",
        }.get(source, "我记得")
        parts.append(f"{qualifier}：{summary}")
    return "；".join(parts)[:max_chars]


def _dialogue_provider(provider: ModelProvider | None) -> DialogueProvider | None:
    if callable(getattr(provider, "generate_dialogue_line", None)) and callable(
        getattr(provider, "generate_player_dialogue_line", None)
    ):
        return cast(DialogueProvider, provider)
    return None


def _exchange(
    provider: DialogueProvider,
    scene_id: str,
    premise: str,
    speaker: DecisionContext,
    participants: tuple[str, ...],
    turns: tuple[SceneDirection | str, ...],
    *,
    result: ServiceResult | None = None,
    prefix: str = "dialogue",
    private_hint: str = "",
) -> tuple[SceneLine, ...]:
    """Alternate customer and Jill. A literal turn is a rule-owned order."""
    # Only the speaker sees their recollections. Directions and the transcript are shared.
    speaker_premise = f"{premise} 角色记得：{private_hint}。"[:220] if private_hint else premise
    lines: list[SceneLine] = []
    transcript: list[DialogueUtterance] = []
    for index, turn in enumerate(turns):
        actor = speaker.actor.agent_id if index % 2 == 0 else "jill"
        expression = "neutral"
        if isinstance(turn, str):
            text = turn
        elif actor == "jill":
            player = PlayerDialogueTurnContext(
                scene_id, index, len(turns), premise, participants, tuple(transcript), result, turn,
            )
            draft = provider.generate_player_dialogue_line(player)
            text = validate_player_dialogue_output(
                {"expression_id": draft.expression_id, "text": draft.text}, player
            ).text
        else:
            customer = DialogueTurnContext(
                scene_id, index, len(turns), speaker_premise, speaker, participants, tuple(transcript), result, turn,
            )
            draft = provider.generate_dialogue_line(customer)
            line = validate_dialogue_output(
                {"expression_id": draft.expression_id, "text": draft.text}, customer
            )
            text, expression = line.text, line.expression_id
        lines.append(SceneLine(f"{prefix}_{index + 1}", actor, SPEAKER_PORTRAITS[actor], expression, text))
        transcript.append(DialogueUtterance(actor, text))
    return tuple(lines)


@dataclass(frozen=True, slots=True)
class SceneDialogue:
    experience_mode: str
    report_error: Callable[[str, Exception], None]

    def feedback(
        self, order: DrinkOrder, result: ServiceResult, event_id: int,
        scene_id: str | None, topic: str | None,
    ) -> ScenePackage:
        """Always available, including when a provider fails or a save changes modes."""
        if self.experience_mode == "local":
            return local_dialogue.reaction(order, result, event_id, scene_id)
        return fallback_reaction(order, result, event_id, scene_id=scene_id, event_topic=topic)

    def pre_opening(
        self,
        day_index: int,
        event: Mapping[str, Any],
        display_names: Mapping[str, str],
        current_tick: int,
        engine: SimulationEngine,
        provider: ModelProvider,
    ) -> ScenePackage:
        """Generate the pre-opening exchange from the day's concrete event."""

        if self.experience_mode == "local":
            return local_pre_opening_scene(day_index)

        event_topic = narrative.event_premise(event, display_names, current_tick)
        event_clause = narrative.concise_event_clause(event, display_names, event_topic)
        scene_id = f"pre_opening_day_{day_index}"
        fallback = ScenePackage(
            scene_id,
            (
                SceneLine(
                    "preopen_1",
                    "dana",
                    SPEAKER_PORTRAITS["dana"],
                    "neutral",
                    f"今天外面都在谈{event_clause}。",
                ),
                SceneLine(
                    "preopen_2",
                    "jill",
                    None,
                    "neutral",
                    "总会有人来这里把后半段说完。",
                ),
            ),
        )
        dialogue = _dialogue_provider(provider)
        if dialogue is None:
            return fallback
        premise = (
            f"开店前，Dana 和 Jill 谈起一个具体的城市近况：{event_topic}。"
            "不要谈检查、库存、灯光、开门步骤或点唱机。"
        )
        direction = scene_direction(
            "pre_opening",
            "从当天具体事件自然开口，短暂交换看法，不做开店说明",
            event_topic,
            shift_phase="pre_opening",
            event_topic=event_topic,
            personal_stake="这条消息会影响酒吧今晚听到的谈话",
            unresolved_question="客人会不会带来更确切的消息",
        )
        try:
            lines = _exchange(
                dialogue, scene_id, premise, engine.context_for_agent(current_tick, "dana"),
                ("dana", "jill"), (direction,) * 4, prefix="preopen",
            )
            generated = ScenePackage(scene_id, lines)
            validate_dialogue_scene_flow(generated, scene_type="pre_opening")
            if scene_mentions_event(generated, event_topic):
                return generated
        except Exception as exc:
            self.report_error("pre-opening dialogue generation", exc)
        return fallback

    def arrival(
        self,
        event: Mapping[str, Any],
        display_names: Mapping[str, str],
        current_tick: int,
        engine: SimulationEngine | None,
        *,
        order: DrinkOrder | None = None,
        scene_id: str | None = None,
        shift_phase: str = "first_half",
        reminder: str = "",
        validation_fallback_reporter: Callable[[str], None] | None = None,
    ) -> ScenePackage:
        if self.experience_mode == "local":
            event_id = int(event["event_id"])
            customer = narrative.customer(narrative.participants(event))
            return local_dialogue.arrival(order or order_for_customer(customer, event_id), scene_id, reminder=reminder)
        dialogue = _dialogue_provider(engine.provider if engine else None)
        if engine is None or dialogue is None:
            perspective = narrative.perspective_for_event(event, display_names, current_tick)
            return fallback_scene(
                event,
                display_names,
                current_tick,
                scene_id=scene_id,
                order=order,
                perspective=perspective,
            )

        event_id = int(event["event_id"])
        scene_id = scene_id or f"world_event_{event_id}"
        participants = narrative.participants(event)
        customer = narrative.customer(participants)
        order = order or order_for_customer(customer, event_id)
        public_participants = (customer, "jill")
        # In the original scripts the order is a pause inside a longer
        # conversation. Keep the generated scene to six short beats so the
        # event is established before the fixed order line appears.
        perspective = narrative.narrative_perspective(
            event, customer, display_names, current_tick
        )
        event_topic = perspective.event_topic
        personal_stake = perspective.personal_stake
        unresolved_question = perspective.unresolved_question
        customer_decision_context = engine.context_for_agent(current_tick, customer)
        premise = (
            f"营业中的事件：{event_topic} "
            f"个人利害：{personal_stake}。"
        )
        premise = premise[:220]
        unresolved_threads = (unresolved_question, "顾客还没有说出下一步打算")
        direction = scene_direction(
            "arrival_order", "从一个具体异常或近况开口，不先谈酒", event_topic,
            unresolved_threads=unresolved_threads, shift_phase=shift_phase,
            event_topic=event_topic, personal_stake=personal_stake,
            unresolved_question=unresolved_question,
        )
        lines = _exchange(
            dialogue, scene_id, premise, customer_decision_context, public_participants,
            (
                direction,
                replace(direction, beat="Jill 抓住事件中的一个词追问，不急着给建议"),
                replace(direction, beat="透露事件对自己、关系或今晚选择的实际影响"),
                replace(direction, beat="Jill 用干涩但具体的观察把谈话接回吧台节奏"),
                order.display_text,
                replace(direction, beat="点单打断事件后，Jill 简短确认并留下稍后继续谈的钩子"),
            ),
            private_hint=dialogue_memory_hint(customer_decision_context),
        )
        generated = ScenePackage(scene_id, lines, order=order)
        validate_dialogue_scene_flow(
            generated, scene_type="arrival_order", customer_id=customer
        )
        # A fluent but generic scene is worse than a short local fallback:
        # the day's event must be audible in at least one displayed line.
        if not scene_mentions_event(generated, perspective.anchor):
            if validation_fallback_reporter is not None:
                validation_fallback_reporter("missing_event_anchor")
            return fallback_scene(
                event,
                display_names,
                current_tick,
                scene_id=scene_id,
                order=order,
                perspective=perspective,
            )
        return generated

    def reaction(
        self,
        order: DrinkOrder,
        result: ServiceResult,
        service_event_id: int,
        current_tick: int,
        engine: SimulationEngine | None,
        *,
        scene_id: str | None = None,
        shift_phase: str = "first_half",
        event_topic: str | None = None,
        personal_stake: str | None = None,
        unresolved_question: str | None = None,
    ) -> ScenePackage:
        if self.experience_mode == "local":
            return local_dialogue.reaction(order, result, service_event_id, scene_id)
        dialogue = _dialogue_provider(engine.provider if engine else None)
        if engine is None or dialogue is None:
            return fallback_reaction(
                order,
                result,
                service_event_id,
                scene_id=scene_id,
                event_topic=event_topic,
                personal_stake=personal_stake,
                unresolved_question=unresolved_question,
            )
        scene_id = scene_id or f"order_result_{service_event_id}"
        participants = (order.customer_id, "jill")
        premise = result_premise(
            order,
            result,
            event_topic,
            personal_stake,
            unresolved_question,
        )
        unresolved_threads = (
            unresolved_question or "刚才谈到的事情还没有结论",
            personal_stake or "这件事对顾客今晚的选择仍有影响",
        )
        customer_decision_context = engine.context_for_agent(
            current_tick, order.customer_id
        )
        premise = premise[:220]
        direction = scene_direction(
            "service_reaction", "短暂确认出杯事实，然后回到人物正在处理的事件", premise,
            unresolved_threads=unresolved_threads, shift_phase=shift_phase,
            event_topic=event_topic, personal_stake=personal_stake,
            unresolved_question=unresolved_question,
        )
        lines = _exchange(
            dialogue, scene_id, premise, customer_decision_context, participants,
            (
                direction,
                replace(direction, beat="Jill 用一句短话承认服务结果，再接回顾客刚才提到的事件细节"),
                replace(direction, beat="回到事件的未解决问题，留下继续营业时可以再谈的具体钩子"),
            ),
            result=result,
            private_hint=dialogue_memory_hint(customer_decision_context),
        )
        goodbye = SceneLine(
            "dialogue_4", order.customer_id, SPEAKER_PORTRAITS[order.customer_id], "neutral",
            fallback_departure(
                order.customer_id, event_topic or "",
                personal_stake, service_event_id,
            ),
        )
        generated = ScenePackage(scene_id, (*lines, goodbye))
        validate_dialogue_scene_flow(
            generated, scene_type="service_reaction", customer_id=order.customer_id
        )
        if event_topic and not scene_mentions_event(generated, event_topic):
            return fallback_reaction(
                order,
                result,
                service_event_id,
                scene_id=scene_id,
                event_topic=event_topic,
                personal_stake=personal_stake,
                unresolved_question=unresolved_question,
            )
        return generated
