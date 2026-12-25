"""制作配额与强化前检查；只判断数据，不向游戏发送操作。"""

from dataclasses import dataclass

from function.card_enhancer.runtime.models import CardInfo, CellKind, ItemInfo, PopupKind, RecognitionError
from function.card_enhancer.ui.plan_store import validate_plan
from function.card_enhancer.ui.stage_constraints import side_star_choices, used_side_stars
from function.card_enhancer.ui.card_pack_cards import PACK_ONLY_QUALITIES


POLICIES = ("bound_only", "unbound_only")
# 库存接近或超过七行时，仍留一行额度补齐缺口。制卡和开包共享额度，不能超过实际空位。
MAX_USABLE_STOCK = 49
MAX_CONGESTED_BATCH = 7
CLOVER_NAMES = {**{level: f"{level}级四叶草" for level in range(1, 7)},
                7: "超能四叶草", 8: "SS四叶草", 9: "SSS四叶草", 10: "SSR四叶草", 11: "生肖四叶草"}


def check_policy(policy):
    """未知策略必须拒绝，避免放宽消耗权限。"""
    if policy not in POLICIES:
        raise ValueError("绑定策略无效")


def binding_allowed(policy, bound, role, star=None, *, max_unbound_side_star=0):
    """仅绑定的不绑卡权限只给副卡，始终包括0星，不给临时主卡、草或香料。"""
    check_policy(policy)
    if type(bound) is not bool:
        return False
    if policy == "unbound_only":
        return not bound
    return bound or (role == "side" and type(star) is int and 0 <= star <= max_unbound_side_star)


def side_binding_allowed(plan, bound, star):
    """库存、预留、配卡和提交前校验使用同一副卡上限。"""
    return binding_allowed(plan["binding_policy"], bound, "side", star,
                           max_unbound_side_star=plan.get("max_unbound_side_star", 0))


def side_qualities(plan, main_star, side_star):
    """副卡品质由有效路径、实际副卡星级和总开关共同决定，不按主卡星级猜测。"""
    if not 0 <= main_star < plan["enhancement_limit"] or not 0 <= side_star < plan["enhancement_limit"]:
        return ()
    qualities = plan["stages"][main_star].get("qualities", ()) if main_star < 3 else ("good", "medium", "bad")
    return tuple(quality for quality in qualities if quality == "good" or
                 (plan["allow_non_good_0_9"] and side_star <= 9))


def material_side_stars(plan, quality):
    """汇总上限以内真正用到该品质的副卡星级；灰掉的后续路径不扩大范围。"""
    return frozenset(star for main_star, stage in enumerate(plan["stages"][:plan["enhancement_limit"]])
                     for star in used_side_stars(stage["subs"]) if quality in side_qualities(plan, main_star, star))


def can_make_material(plan, quality, star):
    """仅绑定不制造0星好卡；中差卡仅在有效路径需要时制造0星，库存资格另行判断。"""
    return (0 <= star <= 9 and star < plan["enhancement_limit"] and
            not (plan["binding_policy"] == "bound_only" and quality == "good" and star == 0) and
            (quality == "good" or (star == 0 and 0 in material_side_stars(plan, quality))))


def can_make_recipe(plan, quality):
    """该品质配方允许制造至少一档即可展示为可用，不证明当前配方、素材或香料足够。"""
    return any(can_make_material(plan, quality, star) for star in range(10))


def material_source_hint(plan, quality):
    """返回品质列的方案来源说明；是否能获取仍以执行器实际库存为准。"""
    if can_make_recipe(plan, quality):
        return "制造并使用"
    if not material_side_stars(plan, quality):
        return "当前设置不使用"
    return "据强化路径，不制造，仅开卡包获取" if plan["use_card_packs"] else "据强化路径，不制造，仅清库存"


def is_completed_card(plan, card, rules, target_star=None):
    """停止计数与完成绿勾共用规则；B成品也必须符合本次绑定策略。"""
    if (card.kind != CellKind.CARD or type(card.star) is not int or type(card.bound) is not bool or
            card.star != plan["enhancement_limit"]):
        return False
    if plan["mode"] == "target_card_interrupt":
        return card.precise_name == plan.get("target_card") and card.bound and target_star == card.star
    if not card.precise_name or not card.precise_name.endswith("-0"):
        return False
    name = card.precise_name.removesuffix("-0")
    return (name in plan["use_cards"] and name in rules and rules[name].quality == "good" and
            binding_allowed(plan["binding_policy"], card.bound, "main", card.star))


def card_scope_reason(plan, card, rules, target_star=None):
    """返回卡片不在本次使用范围的原因，空字符串表示可作主卡/副卡/目标预留。

    Args:
        plan: 本次方案中用卡、路径、绑定策略、上限和A目标等字段。
        card: 实际识别的卡片，不能把未知属性当不绑或0星。
        rules: 本地核准的副卡来源及品质映射，包括卡包专属。
        target_star: A唯一绑定目标的实际星级；未确认时为None，B不使用。

    Returns:
        str: 非空为灰显原因；只说明方案范围，不代表当前已被挑进卡槽。
    """
    if card.kind != CellKind.CARD or card.precise_name is None or type(card.star) is not int or type(card.bound) is not bool:
        return "卡片身份、星级或绑定未确认"
    limit = plan["enhancement_limit"]
    target = plan.get("target_card") if plan["mode"] == "target_card_interrupt" else None
    if target and card.precise_name == target:
        if not card.bound:
            return "A目标必须绑定"
        if target_star is None:
            return "A目标数量或星级未确认"
        return "A目标已达强化上限" if card.star >= limit else ""
    base = card.precise_name.removesuffix("-0")
    if not card.precise_name.endswith("-0"):
        return "素材卡必须是不转-0卡面"
    if base not in plan["use_cards"] or base not in rules:
        return "不是本次选用的素材卡"
    if base in PACK_ONLY_QUALITIES and not plan["use_card_packs"]:
        return "卡包专属卡未启用开卡包"
    if not 0 <= card.star < limit:
        return "已达或超过强化上限，受保护不使用"
    quality = rules[base].quality
    if quality != "good" and not plan["allow_non_good_0_9"]:
        return "当前设置仅使用好卡"
    scope_plan, demand = plan, ()
    if target:
        if target_star is None:
            return "A目标尚未确认"
        if target_star >= limit:
            return "A目标已达强化上限"
        demand = used_side_stars(plan["stages"][target_star]["subs"])
        if not demand or card.star > max(demand):
            return "超过A目标当前副卡路径的制备上限"
        scope_plan = dict(plan, enhancement_limit=max(demand))
    main = quality == "good" and card.star < scope_plan["enhancement_limit"]
    side = (card.star in material_side_stars(scope_plan, quality) or
            (target and card.star in demand and quality in side_qualities(plan, target_star, card.star)))
    if not main and not side:
        return "有效强化路径不使用该星级或品质"
    if ((main and binding_allowed(plan["binding_policy"], card.bound, "main", card.star)) or
            (side and side_binding_allowed(plan, card.bound, card.star))):
        return ""
    return "绑定状态不符合当前策略"


def choose_item(items, name, policy, role, minimum=1):
    """在指定种类中挑合格堆叠，不跨种类降级。"""
    check_policy(policy)
    candidates = [item for item in items if not item.empty and item.name == name and
                  type(item.count) is int and item.count >= minimum and binding_allowed(policy, item.bound, role)]
    if not candidates:
        raise RecognitionError(f"[强卡测试] [道具] 缺少符合绑定策略的{name}（至少{minimum}份）")
    return candidates[0]


def allows_clover_fallback(plan, name):
    """仅对方案指定的同级低级草开放替代，不改变主副卡、香料或其他草的绑定限制。"""
    return (plan["binding_policy"] == "bound_only" and plan.get("allow_unbound_low_clovers") is True
            and name in (CLOVER_NAMES[1], CLOVER_NAMES[2]))


def choose_clover(items, level, plan, minimum=1):
    """选择下一次实际取用的草。卡包备料预测多次时，绑定与可替代库存可依次消耗。"""
    name = CLOVER_NAMES[level]
    if not allows_clover_fallback(plan, name):
        return choose_item(items, name, plan["binding_policy"], "clover", minimum)
    stacks = [item for item in items if not item.empty and item.name == name]
    bound = [item for item in stacks if item.bound is True and type(item.count) is int and item.count > 0]
    if sum(item.count for item in bound) >= minimum:
        return bound[0]
    # 绑定堆叠读数未知时不能据此判定已耗尽，避免误用不绑草。
    if any(not item.empty and item.name is None for item in items) or any(type(item.bound) is not bool or
           (item.bound and (type(item.count) is not int or item.count < 0)) for item in stacks):
        raise RecognitionError(f"[强卡测试] [道具] 无法确认绑定{name}余量，未使用不绑草")
    unbound = [item for item in stacks if item.bound is False and type(item.count) is int and item.count > 0]
    available = bound + unbound
    if sum(item.count for item in available) < minimum:
        raise RecognitionError(f"[强卡测试] [道具] 缺少符合绑定策略的{name}（至少{minimum}份）")
    return available[0]


def backpack_space(rows):
    """只统计已开放空格，未知占用也占空间；未开放格绝不作为可制作空位。"""
    if not rows or [row.index for row in rows] != list(range(len(rows))) or any(len(row.cells) != 7 for row in rows):
        raise RecognitionError("[强卡测试] [容量] 必须提供完整七列背包")
    cells = [card for row in rows for card in row.cells]
    return sum(card.kind != CellKind.VOID for card in cells), sum(card.kind == CellKind.EMPTY for card in cells)


def batch_limit(requested, free_slots, star_stock, usable_stock, recipe_count, spice_count=None,
                mode="material_rotation", *, batch_acquired=0):
    """限制整轮新增，不因同星或同品质库存充足而拒绝另一用途的必要补缺。

    Args:
        requested: 当前缺口及有限重试备料，不为凑满额度制造无用途的卡。
        free_slots: 完整背包中已开放的空格数，不包括卡槽和未开放格。
        star_stock: 兼容已有调用的库存计数；不再作为单独的数量上限。
        usable_stock: 当前预算库存，含本批新增，不扣预计强化消耗。
        recipe_count: 可用配方数；实际材料不足仍会提前停止。
        spice_count: 所选香料堆叠份数，每张耗5份；0星为None。
        mode: A/B共用整轮额度；A需求另受目标当前副卡路径限制。
        batch_acquired: 本批已分配的新增数，包含所有星级、品质及制卡/开包来源。

    Returns:
        int: 本批最多尝试制作的张数，不代表实际产量。
            本轮额度为max(49-初始工作库存, 7)，所有星级和来源共享，不要求补满。
    """
    values = (requested, free_slots, star_stock, usable_stock, recipe_count, batch_acquired)
    if any(type(value) is not int or value < 0 for value in values) or (spice_count is not None and (type(spice_count) is not int or spice_count < 0)):
        raise ValueError("制作配额需要非负整数")
    if mode not in ("target_card_interrupt", "material_rotation"):
        raise ValueError("强化模式无效")
    if batch_acquired > usable_stock:
        raise ValueError("本批新增数不能大于当前预算库存")
    initial_stock = usable_stock - batch_acquired
    quota = max(0, max(MAX_USABLE_STOCK - initial_stock, MAX_CONGESTED_BATCH) - batch_acquired)
    return min(requested, free_slots, recipe_count, quota,
               spice_count // 5 if spice_count is not None else requested)


@dataclass(frozen=True)
class SelectedCard:
    """被选中的背包实物位置；相同卡面不代表同一张实物。"""
    row: int
    column: int
    card: CardInfo


@dataclass(frozen=True)
class EnhancementCheck:
    """本次组合预期的绑定传播和唯一允许确认的弹窗。"""
    expected_bound: bool
    expected_popup: PopupKind
    slots: tuple = ()
    clover: ItemInfo | None = None


def validate_run(plan, rows, rules):
    """开工前确认方案资源有效，A目标固定卡面确实只存在一张且绑定。"""
    validate_plan(plan)
    backpack_space(rows)
    if any(name not in rules for name in plan["use_cards"]):
        raise RecognitionError("[强卡测试] [方案] 用卡中存在获取途径、图像或品质未核准的卡")
    if plan["mode"] == "target_card_interrupt":
        occupied = [card for row in rows for card in row.cells if card.kind in (CellKind.CARD, CellKind.UNKNOWN)]
        targets = [card for card in occupied if card.precise_name == plan["target_card"]]
        if not targets:
            raise RecognitionError("[强卡测试] [目标] 背包中未找到A模式目标卡，请核对卡名和转职阶段")
        if len(targets) != 1:
            raise RecognitionError("[强卡测试] [目标] A目标同名且同转职卡面必须仅有一张（不同星级也算重复），多余版本请放储藏室")
        if targets[0].bound is not True:
            raise RecognitionError("[强卡测试] [目标] A模式目标卡必须绑定，不能使用不绑或绑定未知的目标")
        if targets[0].kind != CellKind.CARD or type(targets[0].star) is not int:
            raise RecognitionError("[强卡测试] [目标] A目标星级未知，停止以免按错误路径强化")


def usable_material_cards(plan, rows, rules):
    """共用实际素材范围；A目标只驱动需求，永远不计入素材池或品质库存配额。"""
    cards = [card for row in rows for card in row.cells]
    target = plan.get("target_card")
    target_star = next((card.star for card in cards if card.precise_name == target), None) if target else None
    return [card for card in cards if card.precise_name != target and
            not card_scope_reason(plan, card, rules, target_star)]


def validate_crafting(plan, rows, rule, star, policy, rules):
    """制卡也受目标保护与A当前路径上限约束，不能为凑库存制造无用途高星卡。"""
    if type(star) is not int or not 0 <= star <= 9:
        raise ValueError("只能直接制作0～9星")
    validate_run(plan, rows, rules)
    if not rule.craftable:
        raise RecognitionError("[强卡测试] [制作] 不可制作卡包专属卡")
    if policy != plan["binding_policy"] or rule.name not in plan["use_cards"] or rules[rule.name] != rule:
        raise RecognitionError("[强卡测试] [制作] 本次制卡不符合方案用卡与绑定策略")
    target = plan.get("target_card")
    if target and target.rsplit("-", 1)[0] == rule.name:
        raise RecognitionError("[强卡测试] [制作] 不允许制造A目标卡")
    if policy == "bound_only" and rule.quality == "good" and star == 0:
        raise RecognitionError("[强卡测试] [制作] 仅绑定模式不制造0星好卡；请使用绑定香料制作至少1星好卡")
    if not can_make_material(plan, rule.quality, star):
        raise RecognitionError("[强卡测试] [制作] 本次制卡星级或品质不合规")
    if target:
        card = next(card for row in rows for card in row.cells if card.precise_name == target)
        if card.star >= plan["enhancement_limit"]:
            raise RecognitionError("[强卡测试] [制作] A目标已经达到停止星级")
        demand = used_side_stars(plan["stages"][card.star]["subs"])
        if not demand or star > max(demand):
            raise RecognitionError("[强卡测试] [制作] 超出A目标当前所需副卡的星级上限")


def validate_enhancement(plan, rows, selected, slots, clover, rules, current_main_name=None, *, clover_items=None):
    """操作前核对实物、路径、用途、绑定和草；不把配置正确冒充现场放对。

    Args:
        plan: 实际保存的强卡方案。
        rows: 放卡前的完整逻辑背包快照，连续运行时包含已确认的留槽主卡。
        selected: 按主卡、副卡顺序记录的实物位置，不能重复。
        slots: 新截图读取的四槽，未用槽必须为空。
        clover: 新截图读取的草槽，未用草必须为空。
        rules: 本地有效副卡来源与品质规则，专属卡无需配方但禁止制作。
        current_main_name: 调度器本次动作实际选中的素材主卡卡面，用于核对放卡身份；
            不限制下一步继续培养其他已选好卡，也不允许执行层自行换卡。
        clover_items: 放草前的库存快照，启用替代时用于核对是否确实应该取不绑草。

    Returns:
        EnhancementCheck: 绑定预测和允许确认的弹窗身份。

    Raises:
        RecognitionError: 任意现场状态与方案或原始实物记录不一致。
    """
    validate_run(plan, rows, rules)
    def require(condition, message):
        """所有不一致都在提交前停止，不用其他材料偷偷补齐。"""
        if not condition:
            raise RecognitionError("[强卡测试] [强化核对] " + message)
    require(2 <= len(selected) <= 4 and len(slots) == 4, "需要主卡及1～3张副卡")
    positions = [(value.row, value.column) for value in selected]
    require(len(set(positions)) == len(positions), "同一张卡被选择了两次")
    for index, value in enumerate(selected):
        require(0 <= value.row < len(rows) and 0 <= value.column < 7, "卡片绝对位置无效")
        original = rows[value.row].cells[value.column]
        actual = slots[index]
        fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)
        require(fields(original) == fields(value.card) == fields(actual), f"卡槽{index + 1}与选择的实物不同")
        require(actual.kind == CellKind.CARD and actual.precise_name is not None and actual.star is not None and
                type(actual.bound) is bool, "存在卡面、星级或绑定未知的卡")
    require(all(slot.kind == CellKind.EMPTY for slot in slots[len(selected):]), "未用副卡槽存在残留卡")
    main = slots[0]
    require(0 <= main.star < plan["enhancement_limit"], "主卡已达上限或星级无效")
    target = plan.get("target_card")
    is_target = target is not None and main.precise_name == target
    if not is_target:
        base = main.precise_name.removesuffix("-0")
        require(main.precise_name.endswith("-0") and base in plan["use_cards"] and rules[base].quality == "good",
                "素材主卡必须是用卡中的不转好卡")
        require(current_main_name == main.precise_name, "素材主卡不是当前指定培养的卡面")
        if target:
            target_card = next(card for row in rows for card in row.cells if card.precise_name == target)
            require(target_card.star < plan["enhancement_limit"], "A目标已经达到停止星级")
            demand = used_side_stars(plan["stages"][target_card.star]["subs"])
            require(bool(demand) and main.star + 1 <= max(demand), "临时主卡超出A目标当前所需副卡的星级上限")
    require(binding_allowed(plan["binding_policy"], main.bound, "main", main.star), "主卡绑定状态不合规")
    stage = plan["stages"][main.star]
    require(all(slot.kind == CellKind.EMPTY if value is None else
                slot.kind == CellKind.CARD and slot.star in side_star_choices(value)
                for slot, value in zip(slots[1:], stage["subs"])), "副卡星级或数量不符合路径")
    for side in slots[1:len(selected)]:
        require(side.precise_name != target, "A目标被放入副卡槽")
        base = side.precise_name.removesuffix("-0")
        require(side.precise_name.endswith("-0") and base in plan["use_cards"], "副卡不在用卡列表或不是不转卡")
        quality = rules[base].quality
        require(quality in side_qualities(plan, main.star, side.star), "副卡品质、总开关或星级未允许")
        require(side_binding_allowed(plan, side.bound, side.star), "副卡绑定状态不合规")
    level = stage["clover_level"]
    if level == 0:
        require(clover.empty, "本次不使用四叶草，但草槽有残留")
    else:
        require(not clover.empty and clover.name == CLOVER_NAMES[level], "四叶草种类不符合路径")
        if allows_clover_fallback(plan, clover.name) and clover_items is not None:
            require(choose_clover(clover_items, level, plan).bound is clover.bound,
                    "四叶草绑定状态与放草前库存不符")
        else:
            require(binding_allowed(plan["binding_policy"], clover.bound, "clover"), "四叶草绑定状态不合规")
    side_bound = any(card.bound for card in slots[1:len(selected)])
    grass_bound = not clover.empty and clover.bound is True
    popup = PopupKind.NONE
    if not main.bound:
        popup = (PopupKind.BIND_BOTH if side_bound and grass_bound else PopupKind.BIND_CARD if side_bound else
                 PopupKind.BIND_CLOVER if grass_bound else PopupKind.NONE)
    return EnhancementCheck(main.bound or side_bound or grass_bound, popup, tuple(slots), clover)
