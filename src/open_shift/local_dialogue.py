"""Offline shift dialogue. Scene IDs select the same exchange on replay."""

from __future__ import annotations

from dataclasses import replace

from .bridge import SPEAKER_PORTRAITS, SceneLine, ScenePackage
from .drinks import AlcoholRequirement, DrinkOrder, ServiceCategory, ServiceResult
from .off_duty import Exchange
from .recollections import Recall
from .store import story_day_for_scene


# Keep each short conversation together. Never ask for an ingredient or a
# preparation method that the local rules won't grade.
_EXCHANGES = {
    "alma": (
        Exchange("Jill，我刚把工作群静音了。", "你撑得过一杯吗？",
                 "一次都没看。不错嘛。", "趁我还没想起密码，撤了。"),
        Exchange("我今天修好了三台电脑。", "猜猜我这台收银机怎么了。",
                 "别紧张，收银机好着呢。", "你差点就要付我加班费了。明天见。"),
        Exchange("借我支笔。", "你终于决定用纸记密码了？",
                 "原来你在画我。", "拿画像抵酒钱的事，下次再谈。"),
        Exchange("这儿的网还能用吗？", "能。你又要在吧台开工？",
                 "猫的视频确实挺费流量。", "链接发你了。记得开声音。走啦。"),
        Exchange("我改了闹钟的铃声。", "总算不用我的声音了？",
                 "别告诉我你录了新的。", "明早七点，等你准时骂醒我。晚安。"),
    ),
    "sei": (
        Exchange("我想坐门边。", "那儿风大，我把门带上。",
                 "暖和点了？", "暖和了。谢谢你替我留座。晚安。"),
        Exchange("我今天走了条新路。", "捷径？",
                 "多走两站也算捷径？", "那条路有花店，值得绕一下。回头见。"),
        Exchange("还好赶上了。", "你跑过来的？先喘口气。",
                 "下次慢慢走，我会等你。", "嗯。这次回去我保证不跑。"),
        Exchange("外头有只小狗一直跟着我。", "戴红项圈的那只？",
                 "它认得这条街上所有卖吃的店。", "看来今天换它送我回家了。拜拜！"),
        Exchange("我想学着自己调一杯。", "那你得看仔细了。",
                 "第一步记住了吗？", "第一步，先买个摇酒壶。我这就去看看。"),
    ),
    "dorothy": (
        Exchange("Jill，今天有人夸我成熟！", "你付钱雇的？",
                 "好吧，今天确实挺有大人样。", "这句也算，我记下啦。晚安，亲爱的！"),
        Exchange("今天这杯我要给它取个新名字。", "别又拿我的名字做文章。",
                 "你刚才是不是说了个 J？", "好啦，不剧透！菜单上见，亲爱的！"),
        Exchange("猜猜我今天挣了多少？", "够把上次的账结了？",
                 "找你的钱。剩下的省着点。", "留着明天再来考你算术。拜拜！"),
        Exchange("等等，你换发型了？", "我把头发别到耳朵后面了。",
                 "不许给我预约理发师。", "那我明天带发夹来！到时候不许躲哦！"),
        Exchange("我今天穿了双新鞋。", "难怪从街口就能听见你。",
                 "鞋跟够结实的。", "你听好啦！猜猜我走到哪儿了！"),
    ),
    "stella": (
        Exchange("手机先放你那儿。", "响了我也不接。",
                 "它安静了整整一杯的时间。", "偶尔关机也不错。告辞了，Jill。"),
        Exchange("窗边的位子有人吗？", "只有一摞旧杂志。",
                 "那本你可以带走。", "那我不客气了。下次给你带最新一期。"),
        Exchange("今天不用替我叫车。", "难得见你这么不赶时间。",
                 "慢慢来，末班车还早。", "今天想走一段路。你也早些回家。"),
        Exchange("你这儿有失物箱吗？", "找什么？",
                 "这把伞？上周就放在这儿了。", "这次我会看好它。多谢，晚安。"),
        Exchange("我有个关于猫的问题。", "先说好，我家那位不接受采访。",
                 "它只在半夜三点愿意聊天。", "看来它和我家那只作息一样。晚安。"),
    ),
    "dana": (
        Exchange("Jill，今天我也是客人。", "客人得付钱，Boss。",
                 "我看见你往杯底塞钱了。", "多的算小费！我去后面转一圈。"),
        Exchange("刚才搬箱子算不算锻炼？", "算。尤其是搬错那几箱。",
                 "后门还有两箱。", "喝完正好再练一组。后门见！"),
        Exchange("我跟你打个赌。", "先说好，我不跟你掰手腕。",
                 "赌我能不能猜到你想喝什么？", "好吧，这局算你赢！明天再来。"),
        Exchange("这张凳子怎么又矮了？", "你坐的是我放包的那张。",
                 "腿伸得开吗，Boss？", "我明天给你带张像样的凳子。收工！"),
        Exchange("我想给这儿弄个吉祥物。", "你站在门口就行了。",
                 "对，就刚才那个姿势。", "说定啦！明天记得带相机！"),
    ),
}

_OPENINGS = (
    ("Jill，你有没有听见什么声音？", "你口袋里的零钱。", "我还以为是点唱机坏了。", "那东西可没这么准的拍子。"),
    ("今天有人来问我们招不招人。", "你怎么说？", "我说得先问问首席调酒师。", "头衔又涨了。工资呢？"),
    ("门口多了一把伞。", "先放在那儿吧。", "你知道是谁的？", "不知道。等下雨就知道了。"),
    ("我今天学了个新魔术。", "硬币消失的那个？", "你怎么知道？", "因为收银机里少了一枚。"),
    ("我给吧台买了盆植物。", "这次是真的？", "当然。你怎么还记得上次那盆？", "我给它浇了三个月的水。"),
    ("你觉得我适合上电台吗？", "你打算聊什么？", "如何经营一家安静的酒吧。", "先试试安静五分钟。"),
    ("谁把日历翻到下个月了？", "我。", "有什么好日子吗？", "发薪日。"),
    ("Jill，今天我没带零钱。", "怪不得这么安静。", "我换成了这个。", "你往口袋里塞了个铃铛？"),
    ("还记得那个想来应聘的人吗？", "记得。", "他说他想当老板。", "那你得先把围裙还我。"),
    ("门口那把伞终于有人来认了。", "挺好。", "但他走的时候又忘了拿。", "那还是老位置吧。"),
    ("看！硬币又出现了！", "只回来一枚？", "你想看几次魔术？", "照账本看，还差三次。"),
    ("我们的植物长新叶子了。", "我看见了。", "你昨天是不是跟它说话了？", "只是告诉它上班别迟到。"),
    ("电台说我试音通过了。", "恭喜。什么节目？", "午夜助眠。", "你没把音量调到零吧？"),
    ("我把发薪日圈出来了。", "我看见了。", "用的红笔。", "画在日历上就行，别画我手上。"),
    ("Jill，给这家店写句广告词。", "有酒。", "再多写两个字。", "真的有酒。"),
    ("你觉得这幅画挂哪儿好？", "背面朝外就行。", "这是我画的你。", "所以我认出了背面。"),
    ("我好像有点感冒。", "要热水吗？", "想听你说早点回去。", "喝完热水早点回去。"),
    ("冰块掉地上能跳几次？", "你已经试过了？", "三次。", "拖把在后面。"),
    ("今天我把钥匙放在最安全的地方了。", "哪儿？", "我也想知道。", "先看看你手里。"),
    ("有人把一首歌点了六遍。", "我知道。", "你怎么知道？", "你每次都跟着唱错同一句。"),
)

_TASTES = {"sweet": "甜的", "bitter": "苦的", "sour": "酸的", "spicy": "辣的", "bubbly": "带气泡的"}
_REQUESTS = {
    "alma": "来杯{taste}",
    "sei": "我想喝杯{taste}",
    "dorothy": "我要一杯{taste}",
    "stella": "麻烦给我一杯{taste}",
    "dana": "给我来杯{taste}",
}
_ALCOHOL = {
    AlcoholRequirement.REQUIRED: "要有酒精。",
    AlcoholRequirement.FORBIDDEN: "别加酒精。",
    AlcoholRequirement.ANY: "酒精随你。",
}


def _exchange(order: DrinkOrder, scene_id: str | None) -> Exchange:
    # Daily events may repeat. The story day, not the service event allocated
    # after mixing, ties the response to its original setup.
    day = story_day_for_scene(scene_id or "") or story_day_for_scene(order.order_id)
    choices = _EXCHANGES[order.customer_id]
    return choices[(max(1, day) - 1) % len(choices)]


def opening(day: int) -> ScenePackage:
    lines = _OPENINGS[(day - 1) % len(_OPENINGS)]
    return ScenePackage(
        f"pre_opening_day_{day}_local",
        tuple(
            SceneLine(f"preopen_local_{i}", speaker, SPEAKER_PORTRAITS[speaker], "neutral", text)
            for i, (speaker, text) in enumerate(zip(("dana", "jill") * 2, lines, strict=True), 1)
        ),
    )


def _request_text(order: DrinkOrder) -> str:
    request = _REQUESTS[order.customer_id].format(taste=_TASTES[order.preference_tags[0]])
    return f"{request}，{_ALCOHOL[order.alcohol_requirement]}"


def recall_lines(guest: str, recall: Recall) -> tuple[SceneLine, ...]:
    return (
        SceneLine("recall_guest", guest, SPEAKER_PORTRAITS[guest], "neutral", recall.guest),
        SceneLine("recall_jill", "jill", None, "neutral", recall.jill),
    )


def with_recall(scene: ScenePackage, recall: Recall | None) -> ScenePackage:
    if not recall or not scene.order:
        return scene
    guest, reply = scene.lines[:2]
    return replace(scene, lines=(
        guest, replace(reply, text=recall.prompt or reply.text),
        *recall_lines(scene.order.customer_id, recall), *scene.lines[2:],
    ))


def arrival(
    order: DrinkOrder, scene_id: str | None, *, reminder: str = "", exchange: Exchange | None = None,
) -> ScenePackage:
    line_id = "visit_order_1" if exchange else "local_order_1"
    exchange = exchange or _exchange(order, scene_id)
    customer = order.customer_id
    order = replace(
        order,
        display_text=_request_text(order),
        preference_tags=order.preference_tags[:1],
    )
    return ScenePackage(
        scene_id or f"local_order_{order.order_id}",
        (
            SceneLine(line_id, customer, SPEAKER_PORTRAITS[customer], "neutral",
                      exchange.aside + reminder + order.display_text),
            SceneLine("local_order_2", "jill", None, "neutral", exchange.reply),
        ),
        order=order,
    )


def wrong_drink_line(order: DrinkOrder, result: ServiceResult) -> str:
    if result.beverage_id == "failed":
        return "Jill，这杯喝起来有点怪。配方弄混了吗？"
    if order.alcohol_requirement is AlcoholRequirement.REQUIRED and not result.alcoholic:
        return "这杯没加酒精吧？我想喝的是带酒精的。"
    if order.alcohol_requirement is AlcoholRequirement.FORBIDDEN and result.alcoholic:
        return "这杯有酒精？我今天不能喝酒。"
    taste = _TASTES.get(order.preference_tags[0], "清爽的")
    return f"咦？我刚才要的是{taste}呀。"


_TASTING = {
    ServiceCategory.EXACT: {
        "alma": ("嗯，{drink}。你记性倒好。", "这杯{drink}，我挑不出毛病。", "{drink}。就知道你听进去了。"),
        "sei": ("啊，是{drink}。谢谢你。", "嗯，{drink}。就是我想的那个味道。", "{drink}。我想再慢一点喝。"),
        "dorothy": ("{drink}！第一口就满分啦！", "嘘，我跟这杯{drink}独处一秒！", "就是它！亲爱的{drink}！"),
        "stella": ("{drink}。分寸正好。", "这杯{drink}，我很喜欢。", "嗯。{drink}还是你调得好。"),
        "dana": ("就是这杯{drink}，Jill！", "哈！{drink}，正中靶心！", "好一杯{drink}！"),
    },
    ServiceCategory.ACCEPTABLE: {
        "alma": ("{drink}？行啊，这个替代方案我收下了。", "换成{drink}也不错。记下了。"),
        "sei": ("原来{drink}也有这个味道。", "{drink}？嗯，我喜欢这个。"),
        "dorothy": ("哇，{drink}！你还藏着这一手！", "我宣布，{drink}也入选啦！"),
        "stella": ("{drink}。倒是个不错的选择。", "没想到是{drink}。我很满意。"),
        "dana": ("{drink}？好，有想法！", "哈哈，{drink}也对我的胃口！"),
    },
    ServiceCategory.SPECIAL: {
        "alma": ("{drink}还带扩容的？", "这么大杯{drink}，我得腾只手。"),
        "sei": ("这么多{drink}，得慢慢喝了。", "{drink}？啊，要两只手才行。"),
        "dorothy": ("哇！这么大杯{drink}都给我？", "加大的{drink}！我得抱着喝啦！"),
        "stella": ("加大杯的{drink}。还好我不赶时间。", "这杯{drink}的分量倒是出乎意料。"),
        "dana": ("哈！{drink}就得用这么大的杯子！", "好大一杯{drink}！够豪爽！"),
    },
}
_MISSED = {
    "alma": ("是我弄混了。这杯不收钱。", "行，算咱俩发现一个小毛病。下回见。"),
    "sei": ("抱歉，放下吧。这杯不收钱。", "没事，Jill。那我先回去了。"),
    "dorothy": ("这次算我的，不收钱。", "那就把惊喜留到下回吧。拜拜！"),
    "stella": ("是我没听准，不收钱。", "多谢。我想今天就到这里吧。"),
    "dana": ("抱歉，Boss。这杯不收钱。", "好，先收了吧。回头我们再试。"),
}


def ending(customer: str, reply: str, goodbye: str) -> tuple[SceneLine, SceneLine]:
    """Jill's last question and the guest's answer always travel together."""
    return (
        SceneLine("service_reply", "jill", None, "neutral", reply),
        SceneLine("departure", customer, SPEAKER_PORTRAITS[customer], "neutral", goodbye),
    )


def reaction(
    order: DrinkOrder, result: ServiceResult, event_id: int, scene_id: str | None,
    *, exchange: Exchange | None = None, agent_fallback: tuple[str, str] | None = None,
) -> ScenePackage:
    customer = order.customer_id
    if result.category is ServiceCategory.WRONG:
        first = wrong_drink_line(order, result)
        reply, goodbye = _MISSED[customer]
    else:
        choices = _TASTING[result.category][customer]
        day = story_day_for_scene(scene_id or "") or 1
        slot = day if agent_fallback else day - 1
        first = choices[slot % len(choices)].format(drink=result.beverage_name)
        if not agent_fallback and not exchange and order.display_text == _request_text(order):
            exchange = _exchange(order, scene_id)
        # An older order may have no recorded setup.
        reply, goodbye = agent_fallback or (
            (exchange.follow_up, exchange.goodbye) if exchange else ("合口味就好。", "回头见，Jill。")
        )
    portrait = SPEAKER_PORTRAITS[customer]
    return ScenePackage(
        scene_id or f"local_order_result_{event_id}",
        (
            SceneLine("local_result_1", customer, portrait, "neutral", first),
            *ending(customer, reply, goodbye),
        ),
    )
