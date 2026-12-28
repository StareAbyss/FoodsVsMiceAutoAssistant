"""锑食.xlsx / 强卡页的只读摘录与成功率计算，仅供 UI 原型使用。

来源：锑食.xlsx，强卡!B7:U20。
公会等级加成取自用户补充的对照图；第 11 档道具名“生肖四叶草”由用户确认。
"""

from __future__ import annotations

from dataclasses import dataclass
from function.card_enhancer.ui.stage_constraints import MAX_ENHANCEMENT_LEVEL, SIDE_ONE_OR_TWO


# 强卡!F5:H20：主卡星级 × (主卡星级 - 副卡星级)。None 对应表格中的“-”。
GOOD_CARD_BASE = (
    (1.0, None, None),
    (1.0, 0.88, None),
    (0.968, 0.792, 0.608),
    (0.686, 0.555, 0.429),
    (0.495, 0.403, 0.242),
    (0.396, 0.330, 0.201),
    (0.319, 0.264, 0.132),
    (0.264, 0.212, 0.106),
    (0.220, 0.132, 0.060),
    (0.135, 0.045, 0.022),
    (0.125, 0.046, 0.018),
    (0.116, 0.043, 0.017),
    (0.107, 0.0398, 0.0157),
    (0.101, 0.0367, 0.0141),
    (0.095, 0.0336, 0.0126),
    (0.090, 0.031, 0.011),
)

# 内部预测使用统一品质系数；不作为实机显示概率或上传数据。
SIDE_QUALITY_FACTORS = {"good": 1.0, "medium": 0.9, "bad": 0.8}


# 强卡!B7:D18，索引为表格中的四叶草档位。
CLOVER_MULTIPLIERS = (1, 1.2, 1.4, 1.7, 2, 2.4, 2.7, 3, 3.2, 3.6, 4, 4.2)

# 用户补充图中的公会 1~6 级加成；0 表示无公会加成。
GUILD_BONUSES = (0, 0.03, 0.04, 0.06, 0.08, 0.12, 0.16)

# 用户补充图中的 VIP 1~12 级强化加成，VIP 0 视为无加成。
VIP_BONUSES = (0, 0, 0, 0, 0.03, 0.04, 0.05, 0.07, 0.08, 0.09, 0.11, 0.13, 0.15)


@dataclass(frozen=True)
class RecommendedStage:
    sides: tuple[int | None, int | None, int | None]
    clover_level: int
    insurance: bool


# 不绑路径以强卡!O5:T20为底，3→4使用用户确认的一张1星；-1转为None。
# 此处“最优”仅指用户表格记录及补充的推荐路径，
# 不代表对所有材料价格、库存和风险偏好重新求出的全局最优解。
RECOMMENDED_STAGES = (
    RecommendedStage((0, None, None), 0, False),
    RecommendedStage((0, None, None), 0, False),
    RecommendedStage((0, None, None), 0, False),
    RecommendedStage((1, None, None), 0, False),
    RecommendedStage((3, None, None), 0, False),
    RecommendedStage((3, None, None), 0, False),
    RecommendedStage((5, None, None), 2, False),
    RecommendedStage((6, 5, 5), 3, False),
    RecommendedStage((8, 6, 6), 3, False),
    RecommendedStage((9, 7, 7), 3, False),
    RecommendedStage((10, 9, 9), 4, False),
    RecommendedStage((11, 10, 10), 10, False),
    RecommendedStage((12, 11, 11), 11, False),
    RecommendedStage((13, 11, 11), 11, False),
    RecommendedStage((14, None, None), 11, True),
    RecommendedStage((14, None, None), 11, True),
)

# 普通绑定副卡组合只给到12→13，13→14仅设置生肖四叶草，保留已有副卡。
BOUND_RECOMMENDED_STAGES = RECOMMENDED_STAGES[:7] + (
    RecommendedStage((6, None, None), 3, False),
    RecommendedStage((8, 6, 6), 4, False),
    RecommendedStage((9, None, None), 5, False),
    RecommendedStage((10, 8, 8), 6, False),
    RecommendedStage((11, 9, 9), 8, False),
    RecommendedStage((12, 10, 10), 10, False),
)

# 卡包改变副卡组合，四叶草仍按方案的绑定策略选取。
PACK_RECOMMENDED_SIDES = (
    (0, None, None), (0, None, None), (0, None, None),
    (SIDE_ONE_OR_TWO, None, None), (3, None, None), (4, None, None),
    (5, None, None), (6, None, None), (8, 6, 6), (9, 7, None),
    (10, 8, 8), (11, 9, 9), (12, 10, 10), (13, 11, 11),
)


def recommended_clovers(binding_policy: str) -> tuple[int, ...]:
    """按主卡绑定策略选择四叶草，13→14 两套均用生肖。"""
    if binding_policy == "bound_only":
        return tuple(stage.clover_level for stage in BOUND_RECOMMENDED_STAGES) + (11,)
    if binding_policy == "unbound_only":
        return tuple(stage.clover_level for stage in RECOMMENDED_STAGES[:MAX_ENHANCEMENT_LEVEL])
    raise ValueError("未知绑定策略")


def success_probability(
    main_star: int,
    sides: tuple[int | None, int | None, int | None],
    clover_level: int,
    guild_bonus: float,
    vip_bonus: float,
    *,
    qualities: tuple[str | None, str | None, str | None] | None = None,
) -> float | None:
    """复刻强卡!W/Y/U：首副卡全额，其余两张各 1/3，加成后乘四叶草。

    品质系数仅用于内部预测；qualities 未指定时保留 UI 好卡基准。
    明确给出品质时按每张副卡分别乘系数，未知品质、缺副卡、超出差值 0~2 或表中“-”返回 None。
    保险只影响失败后果，不计入表格的成功率公式。
    """
    if not 0 <= main_star < len(GOOD_CARD_BASE) or not 0 <= clover_level < len(CLOVER_MULTIPLIERS):
        return None
    if sides[0] is None or (qualities is not None and len(qualities) != len(sides)):
        return None
    base = 0.0
    for index, side_star in enumerate(sides):
        if side_star is None:
            continue
        if type(side_star) is not int:
            return None
        delta = main_star - side_star
        if not 0 <= delta <= 2:
            return None
        contribution = GOOD_CARD_BASE[main_star][delta]
        if contribution is None:
            return None
        factor = 1.0 if qualities is None else SIDE_QUALITY_FACTORS.get(qualities[index])
        if factor is None:
            return None
        contribution *= factor
        base += contribution if index == 0 else contribution / 3
    return min(1.0, base * (1 + guild_bonus + vip_bonus) * CLOVER_MULTIPLIERS[clover_level])
