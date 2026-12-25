"""逐星路径的副卡选项；界面和方案校验共用，避免导入配置绕过限制。"""

MAX_ENHANCEMENT_LEVEL = 14
SIDE_ONE_OR_TWO = "1_or_2"


def allowed_side_stars(main_star: int, slot: int, *, use_card_packs=False) -> tuple[int | str | None, ...]:
    """返回指定副卡槽的合法星级，None表示不放卡。

    Args:
        main_star: 强化前主卡星级，0～15。
        slot: 副卡槽索引，0～2。
        use_card_packs: 开包时允许3→4的副卡1使用特殊二选一值；保留旧单选用于打开修订。

    Returns:
        副卡1必选星级、不包含None；副卡2/3可不放，低星路径未使用的槽位只有None。
        开包3→4还返回SIDE_ONE_OR_TWO，界面仅显示该特殊选项。

    Raises:
        ValueError: 主卡星级或槽索引越界。
    """
    if type(main_star) is not int or not 0 <= main_star <= 15 or type(slot) is not int or not 0 <= slot <= 2:
        raise ValueError("强化阶段或副卡槽索引无效")
    if main_star <= 5:
        if slot:
            return (None,)
        if main_star == 3 and use_card_packs:
            return (1, 2, SIDE_ONE_OR_TWO)
        return (0,) if main_star < 3 else {3: (1, 2), 4: (3,), 5: (3, 4)}[main_star]
    stars = tuple(range(main_star if slot == 0 else main_star - 1, main_star - 3, -1))
    return stars if slot == 0 else (None,) + stars


def side_star_choices(value) -> tuple[int, ...]:
    """展开一个槽位的允许星级；1或2只占一个副卡槽，不代表同时放两张。"""
    if value is None:
        return ()
    if value == SIDE_ONE_OR_TWO:
        return (1, 2)
    if type(value) is int:
        return (value,)
    raise ValueError("副卡星级选项无效")


def used_side_stars(subs) -> frozenset[int]:
    """汇总路径实际允许使用的星级，供范围、覆盖校验和A制备上限共用。"""
    return frozenset(star for value in subs for star in side_star_choices(value))


def side_star_text(value) -> str:
    """返回面向用户的单槽星级，不把配置标识显示在界面。"""
    return "X" if value is None else "1或2" if value == SIDE_ONE_OR_TWO else str(value)


def resolve_stage_subs(subs, available_stars=(), *, fallback=1) -> tuple[int | None, ...]:
    """将特殊单槽需求落实为一个星级，优先消耗当前库存较多的一档。

    Args:
        subs: 已通过结构校验的三个副卡选项。
        available_stars: 已排除绑定不符和预留实物的可用副卡星级。
        fallback: 两档都缺失时，调用方依据获取资源选择的1或2星。

    Returns:
        tuple: 三个具体星级；1或2只选择一档，不增加副卡数量。
    """
    if SIDE_ONE_OR_TWO not in subs:
        return tuple(subs)
    stars = tuple(available_stars)
    counts = {star: stars.count(star) for star in (1, 2)}
    selected = max(counts, key=lambda star: (counts[star], star)) if any(counts.values()) else fallback
    if selected not in (1, 2):
        raise ValueError("1或2星的补缺星级必须为1或2")
    return tuple(selected if value == SIDE_ONE_OR_TWO else value for value in subs)
