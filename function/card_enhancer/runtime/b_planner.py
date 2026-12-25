"""B模式纯数据调度：所有已选好卡参与培养，每一步都从实际库存重新计划。"""

from dataclasses import dataclass

from function.card_enhancer.runtime.models import CellKind, RecognitionError
from function.card_enhancer.runtime.policy import (
    SelectedCard, backpack_space, binding_allowed, side_binding_allowed, can_make_material, card_scope_reason,
    choose_clover, choose_item, is_completed_card, side_qualities,
)
from function.card_enhancer.runtime.reconciliation import compare_card_inventory
from function.card_enhancer.runtime.vision import SPICE_LEVELS
from function.card_enhancer.ui.plan_store import validate_plan
from function.card_enhancer.ui.stage_constraints import SIDE_ONE_OR_TWO, resolve_stage_subs, side_star_choices


@dataclass(frozen=True)
class CraftAction:
    """本步实际缺口；执行层仍按真实空位和整轮新增额度限量。"""
    name: str
    star: int
    count: int = 1


@dataclass(frozen=True)
class EnhanceAction:
    """按四槽顺序选择实物；临时主卡也必须是已选的不转好卡。"""
    selected: tuple[SelectedCard, ...]
    main_role: str = "material"


@dataclass(frozen=True)
class StopAction:
    """已完成或已确认缺少资源；识别未知另行抛错，不能当库存耗尽。"""
    reason: str


def validate_b_plan(plan, rules):
    """校验B模式及可自下而上制备的路径。"""
    validate_plan(plan)
    if plan["mode"] != "material_rotation":
        raise ValueError("B调度器需要B模式方案")
    validate_execution_plan(plan, rules)


def validate_execution_plan(plan, rules):
    """两种执行模式共用路径校验；A目标的绑定和唯一性须在实扫后另行确认。"""
    validate_plan(plan)
    if any(name not in rules for name in plan["use_cards"]):
        raise ValueError("用卡列表含未通过图像、品质或获取途径校对的卡片")
    if plan["mode"] == "material_rotation" and not any(rules[name].quality == "good" for name in plan["use_cards"]):
        raise ValueError("B模式至少需要选择一种好卡作为主卡")
    for star, stage in enumerate(plan["stages"][:plan["enhancement_limit"]]):
        subs = stage["subs"]
        used = [value for value in subs if value is not None]
        if not used or subs[:len(used)] != used or any(level > star for value in used for level in side_star_choices(value)):
            raise ValueError(f"{star}→{star + 1}路径需连续填写副卡，且副卡星级不能高于主卡")
        if star < 3 and not any(rules[name].quality in stage["qualities"] and
                               (rules[name].quality == "good" or plan["allow_non_good_0_9"])
                               for name in plan["use_cards"]):
            raise ValueError(f"{star}→{star + 1}没有选中的可用副卡品质")


class BPlanner:
    """按星级、用卡顺序挑选库存好卡；制作配方不锁定后续强化卡面。"""

    plan_validator = staticmethod(validate_b_plan)

    def __init__(self, plan, rules, log=lambda text: None):
        self.plan_validator(plan, rules)
        self.plan, self.rules, self.log = plan, rules, log
        self.good_names = [name for name in plan["use_cards"] if rules[name].quality == "good"]
        self.main_priorities = {name: index for index, name in enumerate(self.good_names)}
        self.face_names = {name + "-0" for name in plan["use_cards"]}
        self.current_main = None
        self.recipe_index = 0
        self.blocked_recipes = set()
        self.target_count = None

    @property
    def policy(self):
        return self.plan["binding_policy"]

    @property
    def goal_reached(self):
        return self.target_count is not None and self.target_count >= self.plan["max_result_count"]

    @property
    def pack_star_limit(self):
        return min(9, self.plan["enhancement_limit"] - 1)

    def progress_text(self):
        """库存进度由实际快照得出，不用成功次数替代停止数量。"""
        quantity = "未扫描" if self.target_count is None else f"{self.target_count}/{self.plan['max_result_count']}张"
        return f"所选素材好卡恰为{self.plan['enhancement_limit']}星的库存{quantity}（已有计入，超星不计）"

    def check_target_inventory(self, rows):
        """按完整背包重算停止数量，已有成品计入，不凭强化成功次数累加。

        Args:
            rows: 识别完整的七列库存；允许包含已确认留在主卡槽、仍计入库存的逻辑主卡。

        Returns:
            StopAction | None: 所选不转好卡恰为目标星级的总数达到N时停止。
                成品绑定必须符合策略：仅不绑只计不绑，仅绑定只计绑定。

        Raises:
            RecognitionError: 背包缺行、缺列或卡片属性未知，不能确认库存数量。
        """
        compare_card_inventory(rows, rows)
        self.target_count = sum(is_completed_card(self.plan, card, self.rules) for row in rows for card in row.cells)
        if self.target_count >= self.plan["max_result_count"]:
            return StopAction(f"背包中所选素材好卡恰为{self.plan['enhancement_limit']}星的数量为"
                              f"{self.target_count}张，达到停止条件（至少{self.plan['max_result_count']}张；已有计入，超星不计）")
        return None

    def _main_key(self, card):
        """先推进高星，同星先按用户卡面顺序。

        Args:
            card: 已确认为本次可用不转好卡的实物或预测副本。

        Returns:
            tuple: 不含位置的主卡排序键，真实库存和批量预测共用。
        """
        return (-card.star, self.main_priorities[card.precise_name[:-2]])

    def _set_current_main(self, name):
        """仅记录本次调度的主卡卡面用于核对和展示，不形成独占培养游标。

        Args:
            name: 本次主卡的基础名称；无可用库存主卡时为None。

        Returns:
            None: 仅在卡面改变时更新状态和日志。
        """
        if self.current_main != name:
            self.current_main = name
            if name is not None:
                self.log(f"当前强化主卡：{name}-0")

    def note_craft(self, name):
        """记录实际选择的好卡配方；它不限制库存主卡或后续可选配方。

        Args:
            name: 本次制作的卡片基础名称；中差卡不改变好卡配方记录。

        Returns:
            None: 配方改变时记录日志，不改变卡片库存。
        """
        if name in self.main_priorities:
            index = self.main_priorities[name]
            if index != self.recipe_index:
                self.recipe_index = index
                self.log(f"换制作配方：{name}；强化主卡按库存星级及用卡顺序重新选择")

    def _choose_action(self, action):
        """发布动作前记录实际主卡或配方，跨卡面制备不能沿用上层主卡核对身份。

        Args:
            action: 已根据本轮实物和资源确认的强化、制作或停止动作。

        Returns:
            CraftAction | EnhanceAction | StopAction: 原动作，不改选卡及需求数量。
        """
        if isinstance(action, EnhanceAction):
            self._set_current_main(action.selected[0].card.precise_name[:-2])
        elif isinstance(action, CraftAction):
            self.note_craft(action.name)
        return action

    def _mains(self, star=None, reserved=frozenset()):
        """全部已选好卡均可作主卡，不因配方耗尽或以前培养的卡面而排除。"""
        candidates = [value for value in self.cards if value.card.precise_name[:-2] in self.main_priorities
                      and (star is None or value.card.star == star) and (value.row, value.column) not in reserved
                      and value.card.star < self.plan["enhancement_limit"]
                      and binding_allowed(self.policy, value.card.bound, "main", value.card.star)]
        return sorted(candidates, key=lambda value: (*self._main_key(value.card), value.row, value.column))

    def _recipe(self, name, star, role):
        if not self.rules[name].craftable or not can_make_material(self.plan, self.rules[name].quality, star):
            return False
        if name in self.blocked_recipes:
            return False
        candidates = [item for row in self.recipes for item in row.cells if not item.empty
                      and item.name == self.rules[name].recipe_name and type(item.count) is int and item.count > 0
                      and type(item.bound) is bool and (self.policy != "unbound_only" or not item.bound)]
        if not candidates:
            return False
        # 制作台按扫描顺序选配方，0星无香料，不能假定不绑配方产出绑定主卡。
        if star == 0:
            if role == "main" and self.policy == "bound_only":
                return False
            return binding_allowed(self.policy, candidates[0].bound, role, 0)
        spice_name = next(name for name, level in SPICE_LEVELS.items() if level == star)
        try:
            choose_item(self.spices, spice_name, self.policy, "spice", 5)
        except RecognitionError:
            return False
        return True

    def _direct(self, star, qualities, role="side", count=1):
        if star > 9 or star >= self.plan["enhancement_limit"]:
            return None
        if role == "main":
            names = self.good_names
        else:
            # 0星可制造中差卡；高星中差卡只消耗已有库存，不花香料主动制造。
            names = [name for quality in ("bad", "medium", "good") for name in self.plan["use_cards"]
                     if self.rules[name].quality == quality and quality in qualities and
                     (quality == "good" or (star == 0 and self.plan["allow_non_good_0_9"]))]
        for name in names:
            if self._recipe(name, star, role):
                return CraftAction(name, star, count)
        return None

    def _side(self, star, qualities, reserved):
        candidates = [value for value in self.cards if value.card.star == star and
                      (value.row, value.column) not in reserved and
                      self.rules[value.card.precise_name[:-2]].quality in qualities and
                      side_binding_allowed(self.plan, value.card.bound, star)]
        priorities = {name: index for index, name in enumerate(self.plan["use_cards"])}
        # 优先消耗只能做副卡的不绑卡；同条件先用其他卡面，保留当前培养卡面做临时主卡。
        candidates.sort(key=lambda value: (value.card.bound,
                       value.card.precise_name == f"{self.current_main}-0",
                       priorities[value.card.precise_name[:-2]], value.row, value.column))
        return candidates[0] if candidates else None

    def stage_subs(self, main_star, reserved=frozenset()):
        """特殊3→4单槽先清库存较多的一档；两档都缺时选择有资源可补的一档。

        Args:
            main_star: 本步实际主卡星级。
            reserved: 不能作为本步副卡使用的实物位置。

        Returns:
            tuple: 三个具体副卡星级，不把1或2误算成两份需求。
        """
        subs = self.plan["stages"][main_star]["subs"]
        if SIDE_ONE_OR_TWO not in subs:
            return tuple(subs)
        candidates = [value for value in self.cards if value.card.star in (1, 2) and
                      (value.row, value.column) not in reserved and
                      self.rules[value.card.precise_name[:-2]].quality in side_qualities(self.plan, main_star, value.card.star) and
                      side_binding_allowed(self.plan, value.card.bound, value.card.star)]
        if any(not value.card.bound for value in candidates):
            candidates = [value for value in candidates if not value.card.bound]
        stars = [value.card.star for value in candidates]
        fallback = 1
        if not stars:
            if hasattr(self, "_pack_stock"):
                fallback = next((star for star in (1, 2) if self._pack_stock(self.packs, star)), 1)
            if not hasattr(self, "_pack_stock") or not self._pack_stock(self.packs, fallback):
                fallback = next((star for star in (1, 2) if self._direct(star, side_qualities(self.plan, main_star, star))), 1)
        return resolve_stage_subs(subs, stars, fallback=fallback)

    def _make(self, star, qualities, reserved, role="side", count=1):
        direct = self._direct(star, qualities, role, count)
        if direct:
            return direct
        if star == 0 or "good" not in qualities:
            return StopAction(f"缺少可用的{star}星副卡，且没有可制造的合规配方/香料")
        # 补缺也允许其他已选好卡作临时主卡；中差卡及A目标仍不能参与素材培养。
        mains = self._mains(star - 1, reserved)
        if mains:
            return self._step(mains[0], reserved, "temporary")
        return self._make(star - 1, ("good",), reserved, "main")

    def _step(self, main, reserved=frozenset(), main_role="material"):
        stage = self.plan["stages"][main.card.star]
        if stage["clover_level"]:
            try:
                choose_clover(self.clovers, stage["clover_level"], self.plan)
            except RecognitionError as error:
                return StopAction(str(error))
        selected, occupied = [main], set(reserved) | {(main.row, main.column)}
        subs = self.stage_subs(main.card.star, occupied)
        for index, star in enumerate(subs):
            if star is None:
                continue
            qualities = side_qualities(self.plan, main.card.star, star)
            side = self._side(star, qualities, occupied)
            if side is None:
                # 此时没有剩余合格同星库存；把本路径后面的同星缺口合为一批。
                missing = sum(value == star for value in subs[index:])
                return self._make(star, qualities, frozenset(occupied), count=missing)
            selected.append(side)
            occupied.add((side.row, side.column))
        return EnhanceAction(tuple(selected), main_role)

    def next_action(self, rows, recipes, spices, clovers):
        """先按本次完整快照判断停止，再规划缺口；不乐观增加库存。"""
        stop = self.check_target_inventory(rows)
        if stop is not None:
            return stop
        if any(not item.empty and (item.name is None or type(item.count) is not int or item.count < 0 or
                                  type(item.bound) is not bool) for row in recipes for item in row.cells):
            raise RecognitionError("配方扫描存在名称、数量或绑定未知，不能据此认定某卡无法制造并轮换主卡")
        self.recipes, self.spices, self.clovers = recipes, spices, clovers
        self.cards = [SelectedCard(row.index, column, card) for row in rows for column, card in enumerate(row.cells)
                      if not card_scope_reason(self.plan, card, self.rules)]
        mains = self._mains()
        if mains:
            self._set_current_main(mains[0].card.precise_name[:-2])
            action = self._step(mains[0])
        else:
            self._set_current_main(None)
            levels = range(min(9, self.plan["enhancement_limit"] - 1), -1, -1)
            action = next((made for star in levels if (made := self._direct(star, ("good",), "main"))), None)
        if action is not None:
            if isinstance(action, CraftAction) and backpack_space(rows)[1] == 0:
                return StopAction("背包没有已开放空位，当前路径又缺副卡；请清理背包后再运行")
            if isinstance(action, StopAction) and self.policy == "bound_only" and "香料" in action.reason:
                return StopAction(action.reason + "；没有合规绑定香料继续强化，已停止")
            return self._choose_action(action)
        if self.policy == "bound_only" and not any(item.name in SPICE_LEVELS and item.bound is True and
                                                  type(item.count) is int and item.count >= 5 for item in spices):
            return StopAction("没有可用的绑定香料启动/继续制作，且可培养的绑定低星库存已耗尽")
        return StopAction("可用好卡均无法继续制作，且可培养的低星库存已耗尽")
