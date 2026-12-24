"""开卡包的方案约束；只查询本地目录，不执行开包或更新资源。"""

from copy import deepcopy
from function.card_enhancer.ui.card_pack_cards import PACK_ONLY_QUALITIES
from function.card_enhancer.ui.stage_constraints import SIDE_ONE_OR_TWO, used_side_stars


PACK_QUALITIES = ("good", "medium", "bad")
PACK_SELECTION_MESSAGE = (
    "【用卡设置】强制选择所有卡包可开出卡片；\n"
    "【强化方案】强制勾选“允许0-9星中差卡作为副卡”；\n"
    "【强化方案】3>4的副卡1固定为“1或2”。"
)
PACK_RISK_MESSAGE = "你已勾选允许开卡包补充副卡，导致策略变化您已在勾选弹窗时知悉。"
PACK_PATH_MESSAGE = "开卡包时，1～9星必须在有效路径中各作为副卡出现至少一次；请使用卡包强化路径，不能使用普通最优路径。"


def required_pack_cards():
    """返回核准卡面及品质的卡包卡，包括专属卡；品质内沿用Excel ID顺序。"""
    from function.card_enhancer.ui.card_catalog import cards_for_quality

    return tuple(card for quality in PACK_QUALITIES for card in cards_for_quality(quality)
                 if "卡包可开出" in card.categories)


def normalize_card_pack_plan(plan):
    """旧方案只在内存补齐联动；保留已有优先级、UUID和0→1选择，不写源文件。"""
    normalized = deepcopy(plan)
    if not isinstance(normalized, dict):
        return normalized
    # 旧混合方案没有明确授权星级上限，不能据此消耗高星不绑卡或不绑草。
    if normalized.get("binding_policy") == "mixed_prefer_bound":
        normalized["binding_policy"] = "bound_only"
        normalized["max_unbound_side_star"] = 0
        normalized.pop("allow_unbound_low_clovers", None)
    if normalized.get("use_card_packs") is True and normalized.get("binding_policy") == "unbound_only":
        normalized["use_card_packs"] = False
    if normalized.get("use_card_packs") is not True:
        cards = normalized.get("use_cards")
        if isinstance(cards, list) and all(isinstance(name, str) for name in cards):
            normalized["use_cards"] = [name for name in cards if name not in PACK_ONLY_QUALITIES]
        stages = normalized.get("stages")
        if (isinstance(stages, list) and len(stages) > 3 and isinstance(stages[3], dict) and
                stages[3].get("subs") == [SIDE_ONE_OR_TWO, None, None]):
            stages[3]["subs"][0] = 1
        return normalized
    cards = normalized.get("use_cards")
    stages = normalized.get("stages")
    if (normalized.get("binding_policy") != "bound_only" or
            not isinstance(cards, list) or not all(isinstance(name, str) for name in cards) or
            type(normalized.get("allow_non_good_0_9")) is not bool or
            not isinstance(stages, list) or len(stages) != 16 or
            not all(isinstance(stage, dict) for stage in stages)):
        # 格式损坏不兜底，由原有校验报告，不把缺少字段悄悄修成合法配置。
        return normalized
    required = required_pack_cards()
    target = normalized.get("target_card", "")
    if (normalized.get("mode") == "target_card_interrupt" and isinstance(target, str) and
            target.rpartition("-")[0] in {card.name for card in required}):
        raise ValueError("A模式目标卡属于卡包可开出卡片，不能同时作为副卡；请更换目标或取消开卡包")
    cards.extend(card.name for card in required if card.name not in cards)
    normalized["allow_non_good_0_9"] = True
    for star in (1, 2):
        stages[star]["qualities"] = list(PACK_QUALITIES)
    if stages[3].get("subs") in ([1, None, None], [2, None, None]):
        stages[3]["subs"][0] = SIDE_ONE_OR_TWO
    return normalized


def validate_card_pack_constraints(plan, *, require_path_coverage=False):
    """在结构校验后执行；保存和执行不能绕过UI锁定。3→4起品质仍自动推导。"""
    if not plan["use_card_packs"]:
        if any(name in PACK_ONLY_QUALITIES for name in plan["use_cards"]):
            raise ValueError("卡包专属卡只能在允许开卡包时选用")
        return
    if plan["binding_policy"] == "unbound_only":
        raise ValueError("仅不绑模式不能开卡包，卡包卡片一定绑定")
    if not plan["allow_non_good_0_9"]:
        raise ValueError("开卡包时必须勾选“允许0-9星中差卡作为副卡”")
    missing = [card.name for card in required_pack_cards() if card.name not in plan["use_cards"]]
    if missing:
        raise ValueError("开卡包时必须选择全部卡包可开出卡片：" + "、".join(missing))
    if any(set(plan["stages"][star]["qualities"]) != set(PACK_QUALITIES) for star in (1, 2)):
        raise ValueError("开卡包时1>2、2>3的0星副卡必须允许好中差卡")
    if require_path_coverage:
        covered = set().union(*(used_side_stars(stage["subs"])
                                for stage in plan["stages"][:plan["enhancement_limit"]]))
        missing = sorted(set(range(1, 10)) - covered)
        if missing:
            raise ValueError("卡包强化路径必须让1～9星各作为副卡出现至少一次，当前缺少"
                             + "、".join(f"{star}星" for star in missing)
                             + "；请调整有效路径或提高强化上限，也可取消开卡包。")
