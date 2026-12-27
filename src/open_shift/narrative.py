"""Turn stored event facts into a character's perspective without changing the world."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping


AGENT_IDS = ("dana", "dorothy", "alma", "stella", "sei")


# Only the part of an off-duty action that the guest chooses to tell Jill.
# Keep names, private messages, account balances and simulation ticks out of it.
LIFE_TOPICS = {
    "worked": ("今天的班总算上完了。", "辛苦了。坐吧。", "明天还要接活吗？"),
    "rested": ("今天好好睡了一觉，反倒有点不习惯。", "看来你很需要那一觉。", "今晚打算早点回去吗？"),
    "travelled": ("今天换了条路走，差点没认出这条街。", "还好你认得招牌。", "回去还走那条路吗？"),
    "message_sent": ("消息发出去了，才想起还有句话没说。", "先把手机放下吧。", "再发一条，还是等回音？"),
    "conversation": ("刚才聊天的时候，有句话我没好意思问。", "可以先拿我练练。", "下次见面要问清楚吗？"),
    "visited_bar": ("今天在酒吧碰到个熟人。", "难怪你一直往那边看。", "下回要一起坐吗？"),
    "invitation_created": ("我约了人见面，现在倒有点紧张。", "先坐下缓一缓。", "想好见面说什么了吗？"),
    "invitation_kept": ("今天赴了个约，见了面才发现有好多话想说。", "看来没白去。", "还想再约一次吗？"),
    "invitation_declined": ("我推掉了一个邀约，心里有点过意不去。", "你也有自己的事嘛。", "要不要另约个时间？"),
    "promise_made": ("答应帮忙的时候，我倒是挺干脆的。", "现在觉得棘手了？", "想好从哪儿开始了吗？"),
    "promise_fulfilled": ("答应别人的事总算办完了。", "那今天这杯值得庆祝。", "现在能安心歇会儿了吧？"),
    "promise_broken": ("答应别人的事，我没做到。", "嗯。我听着呢。", "打算先道歉，还是先想办法补救？"),
}


@dataclass(frozen=True, slots=True)
class NarrativePerspective:
    """A character-facing view of an event used by dialogue generation."""

    event_topic: str
    personal_stake: str
    unresolved_question: str
    short_topic: str
    anchor: str

    def __post_init__(self) -> None:
        fields = (
            self.event_topic,
            self.personal_stake,
            self.unresolved_question,
            self.short_topic,
            self.anchor,
        )
        if any(not isinstance(value, str) or not value.strip() for value in fields):
            raise ValueError("narrative perspective fields were invalid")
        if any(len(value) > 240 for value in fields):
            raise ValueError("narrative perspective field was too long")


def participants(event: Mapping[str, Any]) -> tuple[str, str]:
    event_id = int(event["event_id"])
    raw_actor = event.get("actor_id")
    payload = event.get("payload")
    affected_agents = (
        payload.get("affected_agents")
        if isinstance(payload, Mapping)
        else event.get("affected_agents")
    )
    if raw_actor not in AGENT_IDS and isinstance(affected_agents, (list, tuple)):
        affected = [item for item in affected_agents if item in AGENT_IDS]
        if affected:
            raw_actor = affected[0]
    actor = raw_actor if raw_actor in AGENT_IDS else "dana"
    raw_target = event.get("target_id")
    if raw_target not in AGENT_IDS and isinstance(affected_agents, (list, tuple)):
        affected = [item for item in affected_agents if item in AGENT_IDS and item != actor]
        if affected:
            raw_target = affected[0]
    if raw_target in AGENT_IDS and raw_target != actor:
        return actor, str(raw_target)
    candidates = [item for item in AGENT_IDS if item != actor]
    return actor, candidates[event_id % len(candidates)]


def event_premise(
    event: Mapping[str, Any], display_names: Mapping[str, str], current_tick: int
) -> str:
    actor_id, target_id = participants(event)
    actor = display_names.get(actor_id, actor_id.title())
    target = display_names.get(target_id, target_id.title())
    event_type = str(event.get("event_type", "world_event"))
    payload = event.get("payload")
    details = payload if isinstance(payload, Mapping) else {}

    def safe_text(*keys: str, fallback: str = "") -> str:
        """Return a short human-facing payload field, never an internal id."""

        for key in keys:
            value = details.get(key)
            if not isinstance(value, str):
                continue
            candidate = " ".join(value.split()).strip()
            # Internal identifiers are deliberately not passed through to
            # prompts or dialogue.  Reject the whole field if it contains
            # a snake_case implementation token rather than trying to
            # make a partial identifier sound conversational.
            if not candidate or re.search(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", candidate):
                continue
            return candidate[:96].rstrip()
        return fallback

    def safe_int(key: str, fallback: int) -> int:
        try:
            value = int(details.get(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return value

    def with_public_context(text: str) -> str:
        """Keep a day's public headline visible beside a private arc.

        Character-story events remain the authoritative source event.  The
        optional context is only a read-only observation supplied by the
        day's public-world event, so it cannot mutate simulation state.
        """

        if event_type == "public_world_event":
            return text
        context = details.get("public_world_event_context")
        if not isinstance(context, Mapping):
            return text
        headline = " ".join(str(context.get("headline", "")).split()).strip()
        summary = " ".join(str(context.get("summary", "")).split()).strip()
        if not headline:
            return text
        public_text = f"{headline}。{summary}".strip("。 ")
        return f"{text} 城里还传来消息：{public_text}。"[:400]

    if event_type == "public_world_event":
        if details:
            headline = str(details.get("headline", "城市出现了新的公开消息。"))
            summary = str(details.get("summary", ""))
            return f"{headline}。{summary}".strip()
    if event_type == "character_story_stage":
        facts = safe_text("facts", "summary", fallback="一件还没有结论的事")
        return with_public_context(facts)
    templates = {
        "worked": f"{actor}刚结束工作并拿到{safe_int('wage', 120)}信用点，来酒吧向{target}说起这笔收入打算怎么用。",
        "rested": f"{actor}在家休息了{safe_int('duration_minutes', 60)}分钟后遇到{target}，正在考虑今晚要不要改变原定安排。",
        "travelled": f"{actor}从{safe_text('location', fallback='市中心')}赶到酒吧，在吧台碰见{target}，需要解释为什么临时改了路线。",
        "message_sent": f"{actor}刚给{target}发了一条消息，今晚想当面确认对方是否会按消息里的安排行动。",
        "talked": f"{actor}和{target}正在核对上一轮谈话里提到的具体安排，双方还没有确认谁先行动。",
        "bar_visited": f"{actor}来到仍在营业的 VA-11 Hall-A，正好遇见{target}。",
        "invitation_created": f"{actor}刚邀请{target}去{safe_text('location', fallback='酒吧附近')}见面，今晚想确认对方是否答应。",
        "invitation_kept": f"{actor}和{target}按约在{safe_text('location', fallback='酒吧')}碰面，需要决定接下来是否继续这次安排。",
        "invitation_declined": f"{actor}和{target}正在处理一次被拒绝的见面邀请，以及它对双方关系的影响。",
        "promise_made": f"{actor}答应在{safe_int('due_tick', current_tick + 60)}前为{target}做一件事，今晚想确认具体期限。",
        "promise_fulfilled": f"{actor}已经完成答应{target}的安排，正在说明结果和下一步。",
        "promise_broken": f"{actor}没有完成答应{target}的安排，今晚必须解释失约原因。",
        "story_arc_resolved": f"{actor}和{target}刚把一段关系中的进展推进到结果，正在讨论是否继续联系。",
        # goal_id is an internal key; a public goal label may be used if
        # supplied, otherwise keep the spoken premise generic.
        "goal_completed": f"{actor}完成了{safe_text('goal_name', 'goal_label', fallback='工作目标')}，今晚要告诉{target}这会怎样改变下一步计划。",
        "goal_created": f"{actor}设定了{safe_text('goal_name', 'goal_label', fallback='新的工作目标')}，想听{target}对执行办法的看法。",
    }
    event_type = {"conversation": "talked", "visited_bar": "bar_visited"}.get(event_type, event_type)
    if event_type in templates:
        return with_public_context(templates[event_type])

    # Unknown event types are implementation details, not dialogue. Use
    # an explicitly public field when one exists, otherwise describe the
    # social situation without exposing the event key.
    detail = safe_text(
        "headline", "summary", "subject", "description", "detail", "location"
    )
    if detail:
        return with_public_context(f"{actor}想和{target}当面确认一件事：{detail}。")
    return with_public_context(f"{actor}和{target}刚碰到一件需要当面确认的事，今晚想把话说清楚。")


def narrative_perspective(
    event: Mapping[str, Any],
    customer: str,
    display_names: Mapping[str, str],
    current_tick: int,
) -> NarrativePerspective:
    """Translate world state into the customer's immediate problem.

    The public event is useful as canon, but its headline is not dialogue.
    This layer gives each customer a concrete stake and a decision they
    can actually bring to the bar.
    """

    name = display_names.get(customer, customer.title())

    def safe_narrative(value: Any, fallback: str) -> str:
        # Provider-sourced fields may contain control characters or grow
        # beyond the bounded story-node topic contract. Normalize them at
        # the boundary while keeping StoryGraphNode validation strict.
        text = " ".join(str(value or "").split()).strip()
        text = "".join(char if ord(char) >= 32 else " " for char in text)
        text = " ".join(text.split()).strip()
        return (text or fallback)[:240]

    event_type = str(event.get("event_type", "world_event"))
    raw_payload = event.get("payload")
    details = raw_payload if isinstance(raw_payload, Mapping) else event
    event_key = str(details.get("event_key", ""))
    if event_type in LIFE_TOPICS and event.get("actor_id") == customer:
        topic, _, question = LIFE_TOPICS[event_type]
        anchor = short_event_topic(topic, 8)
        return NarrativePerspective(topic, "我想听听 Jill 的看法。", question, anchor, anchor)
    if event_type == "character_story_stage":
        facts = clean_story_text(details.get("facts"), "一件还没有说完的事")
        stake = clean_story_text(details.get("stake"), "这件事已经影响到今晚的安排。")
        stance = clean_story_text(details.get("stance"), "我还没想好该怎么处理。")
        question = clean_story_text(details.get("choice"), "现在要不要先做个决定？")
        follow_up = clean_story_text(details.get("follow_up"), "这件事还会继续影响之后的安排。")
        title = clean_story_text(details.get("title"), "今晚要谈的事")
        public_context = details.get("public_world_event_context")
        if isinstance(public_context, Mapping):
            headline = clean_story_text(public_context.get("headline"), "")
            summary = clean_story_text(public_context.get("summary"), "")
            if headline:
                facts = f"{facts} 城里还传来消息：{headline}。{summary}"[:240]
        return NarrativePerspective(
            safe_narrative(facts, "一件还没有说完的事"),
            safe_narrative(f"{stake} {stance}", "这件事已经影响到今晚的安排。"),
            safe_narrative(f"{question} 后续：{follow_up}", "现在要不要先做个决定？"),
            safe_narrative(title, "今晚要谈的事"),
            short_event_topic(safe_narrative(title, "今晚要谈的事"), 18),
        )
    day_one = {
        ("alma", "city_news_day_1_transit"): (
            "明早去见客户的路线临时改了，我得在改期和绕远路之间选一个。",
            "这会不会让客户以为我又迟到了。",
            "明早到底改路线，还是干脆把见面往后挪？",
            "路线",
        ),
        ("sei", "city_news_day_1_night_market"): (
            "夜市重新开了几摊，明晚接人的路线上会多出一大段人流。",
            "人一多，护送就不能再照原来的路线走。",
            "我是换一条路，还是提前出发避开人群？",
            "夜市",
        ),
        ("dorothy", "city_news_day_1_weather"): (
            "雨停得比预报早，可我原定的约见已经被积水拖延了。",
            "再改一次时间，可能就会让对方觉得我在敷衍。",
            "这次约见要不要恢复，还是继续往后推？",
            "约见",
        ),
    }
    selected = day_one.get((customer, event_key))
    if selected is not None:
        topic, stake, question, anchor = selected
        short_topics = {
            "alma": "明早见客户的安排",
            "sei": "明晚那条接人路线",
            "dorothy": "那场被积水耽误的约见",
        }
        return NarrativePerspective(
            safe_narrative(topic, "今晚要谈的事"),
            safe_narrative(stake, "这件事已经影响到今晚的安排。"),
            safe_narrative(question, "现在要不要先做个决定？"),
            safe_narrative(short_topics.get(customer, anchor), "今晚要谈的事"),
            short_event_topic(safe_narrative(anchor, "今晚要谈的事"), 18),
        )

    category = str(details.get("category", "local"))
    category_topics = {
        "city": ("城里的交通变化已经影响到我的安排", "改路线还是改时间"),
        "security": ("最近的安保变化让我不能照原计划行动", "冒险照旧，还是先换个方案"),
        "technology": ("这次技术故障正好卡在我的工作安排上", "等它恢复，还是先找替代办法"),
        "health": ("这条健康消息让我得重新安排一次见面", "照原计划去，还是先推迟"),
        "economy": ("这阵子的生意变化已经碰到我的收入安排", "先保住眼前的事，还是押下一步"),
        "culture": ("这件城里的新鲜事打乱了我原来的约定", "顺着变化走，还是按原计划"),
        "local": ("今天的变化正好撞上我手头的一件事", "现在处理，还是等情况明朗一点"),
    }
    base, choice = category_topics.get(category, category_topics["local"])
    if event_type != "public_world_event":
        topic = event_premise(event, display_names, current_tick)
        topic = f"{name}得处理一件已经影响到自己安排的事：{short_event_topic(topic, 48)}。"
    else:
        headline = short_event_topic(str(details.get("headline", "")), 24)
        if category == "city" and headline:
            topic = f"{headline}已经打乱我的安排，今晚得在改路线和改期之间选一个。"
        else:
            topic = f"{base}，今晚得先决定下一步。"
    stake = f"这件事已经影响到{name}今晚的安排，不能只当成闲聊。"
    question = f"{choice}？"
    anchor = short_event_topic(topic, 18)
    safe_topic = safe_narrative(topic, "今晚要谈的事")
    safe_stake = safe_narrative(stake, "这件事已经影响到今晚的安排。")
    safe_question = safe_narrative(question, "现在要不要先做个决定？")
    safe_anchor = short_event_topic(safe_narrative(anchor, "今晚要谈的事"), 18)
    return NarrativePerspective(
        safe_topic,
        safe_stake,
        safe_question,
        short_event_topic(safe_topic, 32),
        safe_anchor,
    )


def clean_story_text(value: Any, fallback: str) -> str:
    text = " ".join(str(value or "").split()).strip()
    if not text or re.search(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text):
        return fallback
    return text[:240]


def perspective_for_event(
    event: Mapping[str, Any], display_names: Mapping[str, str], current_tick: int
) -> NarrativePerspective:
    return narrative_perspective(
        event,
        customer(participants(event)),
        display_names,
        current_tick,
    )


def short_event_topic(event_topic: str | None, limit: int = 36) -> str:
    """Keep one concrete event clause short enough for a dialogue line."""

    topic = " ".join(str(event_topic or "").split()).strip()
    if not topic:
        return "今晚的具体打算"
    topic = re.split(r"[。！？!?；;]", topic, maxsplit=1)[0].strip()
    if len(topic) > limit:
        topic = topic[:limit].rstrip("，,：: ")
    return topic or "今晚的具体打算"


def concise_event_clause(
    event: Mapping[str, Any], display_names: Mapping[str, str], event_topic: str
) -> str:
    """Turn a world event into one short spoken clause for local fallback."""

    details = event.get("payload")
    if isinstance(details, Mapping):
        headline = str(details.get("headline", "")).strip()
        if headline:
            return headline[:48]
    actor_id, target_id = participants(event)
    actor = display_names.get(actor_id, actor_id.title())
    target = display_names.get(target_id, target_id.title())
    clauses = {
        "worked": f"{actor}刚下班",
        "rested": f"{actor}刚休息过",
        "travelled": f"{actor}临时改了路线",
        "message_sent": f"{actor}发给{target}的消息",
        "talked": f"{actor}和{target}刚谈过的安排",
        "invitation_created": f"{actor}发给{target}的邀约",
        "invitation_kept": f"{actor}和{target}约好的见面",
        "invitation_declined": f"{actor}拒绝{target}的那次邀约",
        "promise_made": f"{actor}答应{target}的事",
        "promise_fulfilled": f"{actor}已经替{target}办妥的事",
        "promise_broken": f"{actor}没能替{target}办成的事",
    }
    return clauses.get(str(event.get("event_type", "")), event_topic[:48])


def customer(participants: tuple[str, str]) -> str:
    if participants[0] == "dana":
        return participants[1]
    return participants[0]
