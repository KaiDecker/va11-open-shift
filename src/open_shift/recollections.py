"""Short, public callbacks to things a regular told Jill on an earlier shift."""

from __future__ import annotations

from typing import NamedTuple

from .store import WorldStore


class Recall(NamedTuple):
    previous: str
    cue: str
    today: tuple[str, ...]
    guest: str
    jill: str
    prompt: str = ""


# The cue must occur in the guest's own words on the matching visit. Today's
# event supplies the connection, never the identity or outcome of a past plan.
_RECALLS = {
    "alma": (
        Recall("character_story_stage", "资料", ("message_sent", "worked", "invitation_kept", "conversation"),
               "嗯。我现在连点杯酒都想先问你是不是 Jill。", "是我。本人。",
               "上回客户资料传错之后，你是不是见谁都先核对名字？"),
        Recall("worked", "下班", ("rested", "visited_bar"),
               "前几天跟你说下班的时候，我脑子里还开着工呢。", "这回只许你动拿杯子的那只手。"),
        Recall("message_sent", "刷新", ("worked", "rested", "conversation"),
               "今天它倒挺乖的。", "看见了。它在敲吧台。", "上次那根停不下来、老按刷新的手指呢？"),
        Recall("travelled", "导航", ("visited_bar", "invitation_kept", "travelled"),
               "前几天试着不看导航，结果最熟的路还是来你这儿的。", "给你省了一笔更新地图的钱。"),
        Recall("invitation_created", "开场白", ("conversation", "invitation_kept"),
               "上回我还跟你说要调试开场白。真见到人，谁还记得那套。", "我那句“喝什么”倒是从没忘过。"),
        Recall("rested", "屏幕", ("worked", "message_sent"),
               "我前几天才跟你夸过，不用盯屏幕有多舒服。", "嗯。光是听你说，我眼睛都舒服了。"),
        Recall("message_sent", "删改", ("conversation", "invitation_kept"),
               "前几天那条消息我改了快十遍，见了人倒一句都改不了。", "省得你在我面前也找退格键。"),
        Recall("invitation_created", "日历", ("invitation_kept", "conversation"),
               "我上回说手比日历快。现在看，嘴也不慢。", "我这儿只有杯子能让你停一停。"),
        Recall("worked", "一张纸", ("message_sent", "promise_fulfilled", "rested"),
               "我那天把活写满一张纸，才发现纸有个好处。", "不用关通知。"),
    ),
    "sei": (
        Recall("character_story_stage", "夜市", ("travelled", "invitation_created", "invitation_kept"),
               "记得每个出口。可你要问摊上卖什么……我一点都想不起来。", "下回去，帮我记一家卖夜宵的。",
               "前几天你说的夜市，那里的路你也记得？"),
        Recall("character_story_stage", "绕路", ("rested", "visited_bar", "worked"),
               "前阵子接人绕路那晚，我满脑子都是路口。现在想想才觉得累。", "今晚这把椅子不着急还。"),
        Recall("travelled", "地图", ("invitation_created", "invitation_kept"),
               "前几天我还说没看地图。要跟人碰面，我可不敢这么走。", "嗯。一个人迷路就够了。"),
        Recall("worked", "排班", ("rested", "visited_bar"),
               "上回我还在这儿想着排班。今天总算只想着坐一会儿了。", "我给你排了个靠吧台的位子。"),
        Recall("message_sent", "三遍", ("conversation", "invitation_kept"),
               "上回发条消息我得读三遍。面对面就好多了。", "当面说三遍也行。我听着。"),
        Recall("rested", "枕头", ("worked", "visited_bar", "travelled"),
               "前几天说的那个枕头，我现在又有点想它了。", "今晚我就不跟它抢人了。"),
        Recall("travelled", "曲子", ("rested", "visited_bar"),
               "嗯，一闭上眼就想得起来。", "这回我把音乐调小点。你哼。", "前几天路上哼的曲子，还记得吗？"),
        Recall("worked", "看不见门", ("rested", "visited_bar"),
               "上回来我想找个看不见门的位子。原来不用一直留神，肩膀真的会轻一点。", "门还是归我看。"),
        Recall("message_sent", "看时间", ("invitation_kept", "conversation", "visited_bar"),
               "前阵子等消息，我总看时间。能见到人就没那么着急了。", "对着人说话，至少知道有人在听。"),
        Recall("conversation", "听得比说得多", ("message_sent", "invitation_created"),
               "记得我说过，聊天的时候我总在听吗？隔着屏幕，我就不知道该等多久。", "想说就发。没人给你计时。"),
    ),
    "dorothy": (
        Recall("character_story_stage", "积水", ("visited_bar", "invitation_created", "invitation_kept", "travelled"),
               "才不要再泡汤！我现在挑地方，先看头顶！", "难怪你进门先检查天花板。",
               "上回积水把约会泡汤了，现在挑地方有经验了吧？"),
        Recall("character_story_stage", "日期", ("message_sent", "conversation", "invitation_created"),
               "前几天那条回信，客气得要命，偏偏没写日期。", "我倒想送对方一本日历。"),
        Recall("visited_bar", "凳子", ("worked", "rested", "visited_bar"),
               "上回我还问小凳子记不记得我。现在一累，倒是我先想它！", "它托我带句话。随时欢迎。"),
        Recall("message_sent", "标点", ("conversation", "invitation_kept", "message_sent"),
               "上回我说标点比字多。你猜当面怎么打感叹号？", "小点声。我猜到了。"),
        Recall("travelled", "红灯", ("invitation_created", "invitation_kept", "travelled"),
               "我前几天跟你数红灯来着。现在一出门就忍不住数！", "数归数，绿了记得走。"),
        Recall("rested", "眼皮", ("worked", "visited_bar"),
               "前几天我跟你说眼皮都没抬，今天它们又想放假了。", "准了。先把杯子放下。"),
        Recall("conversation", "没敢问", ("message_sent", "invitation_kept", "invitation_created"),
               "那天我跟你说有句话没敢问。现在想想，我居然也会怯场。", "嗯。我把那天标在日历上了。"),
        Recall("visited_bar", "冰块", ("travelled", "rested", "visited_bar"),
               "还记得我说冰块会唱歌吗？我在外头也会跟着那个节拍哼！", "原来它还有巡回演出。"),
        Recall("invitation_kept", "台词", ("invitation_created", "conversation"),
               "上次见面我把台词忘光了，这回要不要写在手心呀？", "别写挥手的那只。"),
        Recall("promise_fulfilled", "快夸我", ("worked", "rested", "visited_bar"),
               "今天可不可以什么都不干也讨一句？", "可以。你今天来得刚刚好。", "前几天办成了事，追着我要夸奖的那位呢？"),
    ),
    "stella": (
        Recall("character_story_stage", "顶了班", ("worked", "rested", "promise_made", "invitation_declined"),
               "……我。好吧，我自己也没好到哪儿去。", "放心。这句我不转告她。",
               "前几天是谁心疼 Sei，嫌她替人顶班不肯歇？"),
        Recall("character_story_stage", "时间估得太宽裕", ("invitation_created", "invitation_kept", "promise_fulfilled"),
               "说起时间，上回还笑 Sei 算得太宽裕。其实我偶尔也会。", "我没听见。你的好名声还在。"),
        Recall("message_sent", "措辞", ("conversation", "invitation_kept", "invitation_created"),
               "我哪有……好吧，说出口倒简单得多。", "你这句就没改。挺好。",
               "上回发完消息还在改措辞。这次也打了草稿？"),
        Recall("worked", "清单", ("rested", "visited_bar"),
               "前几天那张工作清单，我现在一点也不想谈。", "那就把今天从单子上划掉。"),
        Recall("rested", "早晚", ("worked", "travelled", "visited_bar"),
               "前几天睡醒分不清早晚，倒让我发现一件事。没看钟也不坏。", "那我站过来一点，替你挡住它。"),
        Recall("travelled", "曲子", ("rested", "visited_bar", "travelled"),
               "前几天路上那段曲子，我偶尔还会哼。只有两小节。", "两小节也行。我这儿没人收门票。"),
        Recall("invitation_created", "开口", ("message_sent", "conversation", "invitation_kept"),
               "约人那天，我光顾着想怎么开口。等人开口，原来也不轻松。", "这一轮我先说。你慢慢来。"),
        Recall("worked", "公事", ("rested", "visited_bar"),
               "上回下了班还在这里谈公事。今天我连一个字都不想提。", "好。今晚这个位子只坐你一个。"),
        Recall("conversation", "一个问题", ("message_sent", "invitation_kept", "conversation"),
               "前几天我说，欠自己一个问题。其实我更在意对方会不会认真听。", "我没忘。你看，有人在听。"),
        Recall("travelled", "慢一点", ("rested", "invitation_kept", "visited_bar"),
               "那天我说，每个路口都劝我慢一点。偶尔照办，感觉倒也不坏。", "我替路口谢谢你。"),
    ),
}


def for_visit(
    store: WorldStore, day: int, guest: str, kind: str, visits: list[tuple[int, str, str]],
) -> Recall | None:
    """Use confirmed arrivals only. Only authored lines become part of the callback."""
    choices = _RECALLS.get(guest, ())
    candidate = None
    for when, previous, scene_id in reversed(visits):
        receipt = store.meta_record(f"dialogue_transcript:{scene_id}")
        if receipt.get("story_day") != when or receipt.get("scene_id") != scene_id:
            continue
        lines = receipt.get("lines")
        if not isinstance(lines, list):
            continue
        spoken = [line for line in lines if isinstance(line, dict) and line.get("speaker_id") == guest]
        if not spoken:
            continue
        # A callback consumes earlier material, even after edits to the script.
        recalled = any(line.get("line_id") == "recall_guest" for line in spoken)
        if recalled and day - when <= 2:
            return None
        opening = spoken[0].get("text")
        if candidate is None and 2 <= day - when <= 5 and isinstance(opening, str):
            candidate = next((item for item in choices
                              if previous == item.previous and kind in item.today and item.cue in opening), None)
        if recalled:
            break
    return candidate
