"""B模式批量需求规划；预计成功的分支只算需求，不进入真实库存账本。"""

from collections import Counter
from dataclasses import dataclass, replace
from math import prod

from function.card_enhancer.runtime.b_planner import BPlanner, CraftAction, EnhanceAction, StopAction
from function.card_enhancer.runtime.card_packs import PackAction
from function.card_enhancer.runtime.models import CardInfo, CellKind, RecognitionError
from function.card_enhancer.runtime.policy import (
    MAX_CONGESTED_BATCH, MAX_USABLE_STOCK, SelectedCard, backpack_space, batch_limit,
    binding_allowed, side_binding_allowed, can_make_material, card_scope_reason, choose_clover, choose_item, side_qualities,
)
from function.card_enhancer.runtime.preparation_reservations import PreparationReservations, reserve_preparations
from function.card_enhancer.runtime.vision import SPICE_LEVELS
from function.card_enhancer.ui.enhancement_reference import GUILD_BONUSES, VIP_BONUSES, success_probability
from function.card_enhancer.ui.stage_constraints import SIDE_ONE_OR_TWO, resolve_stage_subs


MAX_FORECAST_STEPS = 96
MAX_FORWARD_STEPS = 3


class NoRoute(Exception):
    """本条预计路径不满足资源或空间约束；仅舍弃候选，不发送游戏操作。"""


@dataclass(frozen=True)
class PlannedCard:
    """寻路用编号；升级后编号不变，新获取使用负编号，与背包位置隔离。"""
    identity: int
    card: CardInfo
    old: bool = True
    availability: float = 1.0
    random_source: bool = False


@dataclass(frozen=True)
class BatchPlan:
    """有界获取需求；成功分支不承诺产量，按制作/开包前的峰值约束。"""
    demands: tuple[CraftAction | PackAction, ...]
    initial_stock: int
    peak_stock: int
    steps: int
    expected_cleanup: float
    probability_unknown: bool
    preparation_targets: tuple[int, ...] = ()
    partial_target: int | None = None


class DemandLedger:
    """候选计划的私有副本，分配卡片、配方、香料、草和包，防止重复许诺资源。"""

    def __init__(self, planner, rows):
        self.planner = planner
        self.cards = {value.row * 7 + value.column: PlannedCard(value.row * 7 + value.column, value.card)
                      for value in planner.cards}
        self.recipes = [item for row in planner.recipes for item in row.cells]
        self.spices, self.clovers = list(planner.spices), list(planner.clovers)
        self.packs = list(getattr(planner, "packs", None) or ())
        self.jobs = {}
        budget_cards = (planner.acquisition_cards(rows) if hasattr(planner, "acquisition_cards") else planner.cards)
        self.initial_stock = len(budget_cards)
        self.free = backpack_space(rows)[1]
        self.limit = min(self.free, max(MAX_USABLE_STOCK - self.initial_stock, MAX_CONGESTED_BATCH))
        if planner.acquisition_remaining is not None:
            self.limit = min(self.limit, planner.acquisition_remaining)
        self.initial_pools = Counter((value.card.star, planner.rules[value.card.precise_name[:-2]].quality)
                                     for value in budget_cards)
        self.new_pools = Counter()
        self.new_count = self.steps = self.finished = 0
        self.final_attempts = 0
        self.seed_count = 0
        self.expected_sides = self.expected_finished = self.expected_old_sides = self.progress = 0.0
        self.probability_unknown = False
        self.next_identity = -1

    def clone(self):
        """候选分支互不消耗资源，选中后才用其整份模拟状态替换。"""
        result = object.__new__(type(self))
        result.__dict__ = self.__dict__.copy()
        for name in ("cards", "jobs", "initial_pools", "new_pools"):
            setattr(result, name, getattr(self, name).copy())
        for name in ("recipes", "spices", "clovers", "packs"):
            setattr(result, name, list(getattr(self, name)))
        return result

    def mains(self, star=None, forbidden=frozenset()):
        """全部已选好卡参与预计培养，排序与真实库存一致，排除预留实物。"""
        planner, policy = self.planner, self.planner.policy
        return sorted((value for value in self.cards.values() if value.identity not in forbidden and
                       not value.random_source and value.availability > 0 and
                       value.card.precise_name[:-2] in planner.main_priorities and
                       (star is None or value.card.star == star) and
                       value.card.star < planner.plan["enhancement_limit"] and
                       binding_allowed(policy, value.card.bound, "main", value.card.star)),
                      key=lambda value: (*planner._main_key(value.card), value.identity < 0, value.identity))

    def side(self, star, qualities, forbidden):
        """同一实物只分配一次，优先消耗只能做副卡的不绑卡，其他卡面优先于当前主卡卡面。"""
        planner = self.planner
        priority = {name: index for index, name in enumerate(planner.plan["use_cards"])}
        values = [value for value in self.cards.values() if value.identity not in forbidden and value.availability > 0 and
                  value.card.star == star and
                  (set(qualities) >= {"good", "medium", "bad"} if value.random_source else
                   planner.rules[value.card.precise_name[:-2]].quality in qualities) and
                  side_binding_allowed(planner.plan, value.card.bound, star)]
        return min(values, default=None, key=lambda value: (
            value.card.bound,
            value.card.precise_name == f"{planner.current_main}-0",
            priority.get((value.card.precise_name or "")[:-2], len(priority)),
            not value.old, value.identity))

    def stage_subs(self, main_star, forbidden=frozenset()):
        """模拟库存也将1或2落实为一档；缺卡时比较两条补缺分支，不重复占资源。

        Args:
            main_star: 模拟主卡当前星级。
            forbidden: 当前候选中不能借用的卡片编号。

        Returns:
            tuple: 三个具体副卡星级；原方案和真实库存不被改写。
        """
        planner = self.planner
        subs = planner.plan["stages"][main_star]["subs"]
        if SIDE_ONE_OR_TWO not in subs:
            return tuple(subs)
        candidates = [value for value in self.cards.values() if value.identity not in forbidden and value.availability > 0 and
                      value.card.star in (1, 2) and
                      (set(side_qualities(planner.plan, main_star, value.card.star)) >= {"good", "medium", "bad"}
                       if value.random_source else planner.rules[value.card.precise_name[:-2]].quality in
                       side_qualities(planner.plan, main_star, value.card.star)) and
                      side_binding_allowed(planner.plan, value.card.bound, value.card.star)]
        if any(not value.card.bound for value in candidates):
            candidates = [value for value in candidates if not value.card.bound]
        stars = [value.card.star for value in candidates]
        fallback, options = 1, []
        if not stars:
            for star in (1, 2):
                branch = self.clone()
                try:
                    value = branch.supply(star, side_qualities(planner.plan, main_star, star), "side", forbidden)
                except NoRoute:
                    continue
                options.append((value.random_source, branch.score() - self.score(), -star, star))
            if options:
                fallback = max(options)[-1]
        return resolve_stage_subs(subs, stars, fallback=fallback)

    def craft(self, star, qualities, role):
        """新增一个获取需求；峰值不扣预计副卡、不借预计腾出的空位或失败后的资源。"""
        planner = self.planner
        planner.check_control()
        if star > 9 or star >= planner.plan["enhancement_limit"]:
            raise NoRoute("该星级不能直接制造")
        closed = star in planner.preparations.closed_stars
        if role == "main":
            # 任意品质副卡已齐不代表培养主卡已齐；只有预留的好卡才关闭好卡制造。
            closed &= any(value.card.star == star and planner.rules[value.card.precise_name[:-2]].quality == "good"
                          and (value.row, value.column) in planner.preparations.protected for value in planner.cards)
        if closed:
            # 不能借预测中已经吃掉的8星，再提前制造实际背包仍不缺的8星。
            # 等真实强化消耗/降星后重建任务，这一档确实缺失才重新开放制卡。
            raise NoRoute("该星级已有足够预留实物，不为预计未来消耗提前扩张")
        if hasattr(planner, "plan_pack"):
            value = planner.plan_pack(self, star, qualities, role)
            if value is not None:
                return value
        if role == "main":
            names = planner.good_names
        else:
            names = [name for quality in ("bad", "medium", "good") for name in planner.plan["use_cards"]
                     if planner.rules[name].quality == quality and quality in qualities and
                     (quality == "good" or (star == 0 and planner.plan["allow_non_good_0_9"]))]
        for name in names:
            # 预留补缺也走统一制造权限，不能把禁止制造的0星好卡改称副卡后放行。
            if (not planner.rules[name].craftable or name in planner.blocked_recipes or
                    not can_make_material(planner.plan, planner.rules[name].quality, star)):
                continue
            recipe_index = next((index for index, item in enumerate(self.recipes) if not item.empty and
                                 item.name == planner.rules[name].recipe_name and type(item.count) is int and item.count > 0 and
                                 type(item.bound) is bool and (planner.policy != "unbound_only" or not item.bound)), None)
            if recipe_index is None:
                continue
            recipe = self.recipes[recipe_index]
            spice_index = None
            if star:
                spice_name = next(name for name, level in SPICE_LEVELS.items() if level == star)
                try:
                    spice = choose_item(self.spices, spice_name, planner.policy, "spice", 5)
                except RecognitionError:
                    continue
                spice_index = self.spices.index(spice)
            elif role == "main" and planner.policy == "bound_only":
                continue
            bound = recipe.bound or (spice_index is not None and self.spices[spice_index].bound)
            if not binding_allowed(planner.policy, bound, role, star):
                continue
            pool = (star, planner.rules[name].quality)
            if self.new_count >= self.limit:
                continue
            if not batch_limit(1, max(0, self.free - self.new_count),
                               self.initial_pools[pool] + self.new_pools[pool] + self.new_pools[(star, None)],
                               self.initial_stock + self.new_count,
                               recipe.count, self.spices[spice_index].count if spice_index is not None else None,
                               batch_acquired=self.new_count):
                continue
            # 不跨绑定状态或不同堆叠合并，实际执行层一次只选择一个配方和香料堆叠。
            key = (name, star, recipe_index, spice_index)
            self.jobs[key] = self.jobs.get(key, 0) + 1
            self.recipes[recipe_index] = replace(recipe, count=recipe.count - 1)
            if spice_index is not None:
                spice = self.spices[spice_index]
                self.spices[spice_index] = replace(spice, count=spice.count - 5)
            value = PlannedCard(self.next_identity, CardInfo(CellKind.CARD, name + "-0", star, bool(bound)), False)
            self.next_identity -= 1
            self.cards[value.identity] = value
            self.new_count += 1
            self.new_pools[pool] += 1
            return value
        raise NoRoute("缺少合规配方、香料或峰值空位/配额")

    def supply(self, star, qualities, role, forbidden):
        """比较香料直制和全部已选好卡的低星升级，递归仅向更低星追溯。"""
        options = []
        direct = self.clone()
        try:
            value = direct.craft(star, qualities, role)
            if value.random_source:
                # 同星包优先于香料和递归制备；占位卡仅用于需求预算，不作为真实产物。
                self.__dict__ = direct.__dict__
                return value
            options.append((direct, value))
        except NoRoute:
            pass
        if star and "good" in qualities:
            upgrade = self.clone()
            try:
                mains = upgrade.mains(star - 1, forbidden)
                main = mains[0] if mains else upgrade.supply(star - 1, ("good",), "main", forbidden)
                value, _ = upgrade.promote(main, forbidden)
                # 未知品质副卡可用于这一次强化，但不能把其未知结果当成上层已经获得的好卡。
                if value.availability > 0:
                    options.append((upgrade, value))
            except NoRoute:
                pass
        if not options:
            raise NoRoute("缺口无法合规补齐")
        # 直制更省操作；库存拥堵时已有卡片参与的净消耗权重提高。
        chosen, value = max(options, key=lambda option: option[0].score() - self.score())
        self.__dict__ = chosen.__dict__
        return value

    def promote(self, main, forbidden=frozenset(), reach=1.0):
        """预留完整一层已有副卡，再补缺口；模拟成功仅为后续需求选型。"""
        self.planner.check_control()
        if main.random_source or main.availability <= 0:
            raise NoRoute("随机卡包或未确认升级产物不能作为预计好卡主卡")
        if self.steps >= MAX_FORECAST_STEPS:
            raise NoRoute("达到本轮有界预测步数")
        planner, card = self.planner, main.card
        if not binding_allowed(planner.policy, card.bound, "main", card.star):
            raise NoRoute("该卡不能作为临时主卡")
        stage = planner.plan["stages"][card.star]
        occupied = set(forbidden) | {main.identity}
        selected = []
        # 即使第一个副卡缺失，也必须先保护后面已经存在的副卡。
        for star in self.stage_subs(card.star, occupied):
            if star is None:
                continue
            qualities = side_qualities(planner.plan, card.star, star)
            side = self.side(star, qualities, occupied)
            selected.append((star, qualities, side))
            if side is not None:
                occupied.add(side.identity)
        sides = []
        for star, qualities, side in selected:
            if side is None:
                side = self.supply(star, qualities, "side", frozenset(occupied))
                occupied.add(side.identity)
            sides.append(side)
        if self.steps >= MAX_FORECAST_STEPS:
            raise NoRoute("递归制备已用满本轮预测步数")
        level = stage["clover_level"]
        grass = None
        if level:
            try:
                grass = choose_clover(self.clovers, level, planner.plan)
            except RecognitionError as error:
                raise NoRoute(str(error)) from error
            index = self.clovers.index(grass)
            self.clovers[index] = replace(grass, count=grass.count - 1)
        probability = None if main.random_source or any(side.random_source for side in sides) else planner.probability(card.star, sides)
        self.probability_unknown |= probability is None
        # 随机卡包或缺失概率的组合不猜测；不确定时不计后续成功收益，但副卡消耗仍然确定。
        chance = 0.0 if probability is None else probability
        # 后续步骤只有此前的预计升级成功才可执行；失败/降星后真实循环会重新寻路。
        # 这是候选比较用的独立分支近似，不用于扣物品或承诺完成数量。
        reach *= main.availability * prod(side.availability for side in sides)
        self.expected_sides += reach * len(sides)
        self.expected_old_sides += reach * sum(side.old for side in sides)
        fail_star = card.star - 1 if card.star >= 6 else card.star
        self.progress += reach * (chance * (card.star + 1) ** 2 + (1 - chance) * fail_star ** 2 - card.star ** 2) / \
            planner.plan["enhancement_limit"] ** 2
        self.steps += 1
        bound = card.bound or any(side.card.bound for side in sides) or (grass is not None and grass.bound)
        after = replace(main, card=replace(card, star=card.star + 1, bound=bool(bound)), availability=reach * chance)
        for side in sides:
            self.cards.pop(side.identity)
        if after.card.star == planner.plan["enhancement_limit"]:
            self.cards.pop(main.identity)
            # 限制本批最后一档的尝试数量，不把“已准备一次尝试”当作已获得成品。
            # 未知结果不能传给上层，所以只有当前合法主卡的一次可执行末档才到达这里。
            self.final_attempts += 1
            if after.availability > 0:
                self.finished += 1
            self.expected_finished += reach * chance
        else:
            self.cards[main.identity] = after
        return after, chance

    def score(self):
        """连续库存压力加权：旧库存消耗、预计净下降、目标推进，扣新增量和操作成本。"""
        pressure = min(1.0, self.initial_stock / MAX_USABLE_STOCK)
        cleanup = self.expected_sides + self.expected_finished - self.new_count
        return (cleanup * (2 + 6 * pressure) + self.expected_old_sides * (1 + 3 * pressure) +
                self.progress * (4 - 3 * pressure) + self.expected_finished * 4 -
                self.new_count * (0.2 + pressure) - self.steps * 0.15)

    def demands(self):
        """包需求按星级合并并先执行，制卡按卡面/星级/堆叠合并；预测不是库存。"""
        packs, crafts = Counter(), []
        for (name, star, recipe, _spice), count in self.jobs.items():
            if recipe is None:
                packs[star] += count
            else:
                crafts.append(CraftAction(name, star, count))
        return tuple(PackAction(star, count) for star, count in packs.items()) + tuple(crafts)

    def reserve_demands(self, demands):
        """在新账本中重放确定的获取清单，扩批前先扣掉它已占用的配方、香料、卡包和空位。"""
        try:
            for action in demands:
                for _ in range(action.count):
                    if isinstance(action, PackAction):
                        if self.planner.plan_pack(self, action.star, ("good", "medium", "bad"), "side") is None:
                            return False
                    else:
                        quality = self.planner.rules[action.name].quality
                        self.craft(action.star, (quality,), "main" if quality == "good" else "side")
        except NoRoute:
            return False
        return self.demands() == demands


class BatchBPlanner(BPlanner):
    """库存能强化先强化；无可行组合才汇总一轮有界需求，实际产量不足立即重算。"""

    def __init__(self, plan, rules, log=lambda text: None):
        super().__init__(plan, rules, log)
        self.pending = []
        self.last_batch = None
        self.reserved_positions = frozenset()
        self.preparations = PreparationReservations()
        self._preparation_log = None
        self.check_control = lambda: None
        self.acquisition_remaining = None
        self.retry_materials_prepared = False

    def observe_acquisition(self, actual):
        """同轮开包重扫后重算缺口，但未发生强化前不能重新领取一份新增额度。"""
        if self.acquisition_remaining is not None:
            if type(actual) is not int or actual < 0:
                raise RecognitionError("[批量规划] 实际新增数量无效")
            self.acquisition_remaining = max(0, self.acquisition_remaining - actual)

    def observe_enhancement(self):
        """一次强化已确认后，下一轮补缺以新的真实库存建立额度。"""
        self.acquisition_remaining = None
        self.retry_materials_prepared = False

    def _prepare_retry_materials(self, rows, batch):
        """为小批次的一个确定前置主卡准备有限重试素材，失败降星也按实际路径展开。

        Args:
            rows: 获取前的真实背包；预留卡不借给其他任务，不借预计腾出的空位。
            batch: 已能接通至少一步强化的获取清单；随机启动和大批次原样返回。

        Returns:
            BatchPlan: 最多准备七次尝试、且新增总数最多补到七张的小批次。
                失败分支只用于备料，不进入实际库存，不许诺随机品质或强化成功。
        """
        if self.retry_materials_prepared:
            return batch
        self.retry_materials_prepared = True
        if getattr(self, "startup_batch", False) or sum(value.count for value in batch.demands) >= MAX_CONGESTED_BATCH:
            return batch
        ledger = DemandLedger(self, rows)
        ceiling = min(MAX_CONGESTED_BATCH, ledger.limit)
        if self.plan["use_card_packs"]:
            # 随机副卡未必能承担下一步主卡。空位紧张时不能把最后几格都花在预计失败的备料上。
            ceiling = min(ceiling, (ledger.free + 1) // 2)
        if not ledger.reserve_demands(batch.demands) or ledger.new_count >= ceiling:
            return batch

        protected = frozenset(row * 7 + column for row, column in self.preparations.protected)
        tasks = {task.main.row * 7 + task.main.column: task for task in self.preparations.tasks}
        mains = sorted(ledger.mains(), key=lambda value: (value.identity not in tasks, -value.card.star))
        for main in mains:
            task = tasks.get(main.identity)
            if main.identity in protected and task is None:
                continue
            owned = frozenset(row * 7 + column for row, column in task.owned) if task else frozenset({main.identity})
            forbidden = protected - owned
            occupied = set(forbidden) | {main.identity}
            ready = True
            for star in ledger.stage_subs(main.card.star, occupied):
                if star is None:
                    continue
                side = ledger.side(star, side_qualities(self.plan, main.card.star, star), occupied)
                if side is None:
                    ready = False
                    break
                occupied.add(side.identity)
            if not ready:
                continue
            branch = ledger.clone()
            branch.limit = ceiling
            for _ in range(MAX_CONGESTED_BATCH):
                attempt = branch.clone()
                try:
                    after, chance = attempt.promote(main, forbidden)
                except NoRoute:
                    break
                # 只准备失败后的再尝试；必成步骤没有重试需求，不能为凑批量购买。
                branch = attempt
                if chance >= 1 or branch.new_count >= ceiling:
                    break
                failed_star = main.card.star - (main.card.star >= 6)
                main = replace(after, card=replace(after.card, star=failed_star), availability=1.0)
                branch.cards[main.identity] = main
            if branch.new_count > ledger.new_count:
                return replace(batch, demands=branch.demands(), peak_stock=batch.initial_stock + branch.new_count,
                               expected_cleanup=batch.expected_cleanup - (branch.new_count - ledger.new_count),
                               probability_unknown=batch.probability_unknown or branch.probability_unknown)
            # 已有副卡足够覆盖这些尝试时，不为填满额度另找一条无关路线生产。
            return batch
        return batch

    def probability(self, star, sides):
        """按已知副卡品质估算；保留0→1/1→2零星副卡必成规则，未知品质不猜。"""
        if star <= 1 and len(sides) == 1 and sides[0].card.star == 0:
            return 1.0
        settings = self.plan["probability_settings"]
        stars = tuple(value.card.star for value in sides)
        qualities = tuple(self.rules[value.card.precise_name[:-2]].quality for value in sides)
        return success_probability(star, stars + (None,) * (3 - len(stars)),
                                   self.plan["stages"][star]["clover_level"],
                                   GUILD_BONUSES[settings["guild_house_level"]], VIP_BONUSES[settings["vip_level"]],
                                   qualities=qualities + (None,) * (3 - len(qualities)))

    def _can_acquire_main(self, star):
        """是否存在直制主卡资源；随机来源在增量调度器中补充，不伪造配方库存。"""
        return any(self._recipe(name, star, "main") for name in self.good_names)

    def _match(self, main, forbidden=frozenset()):
        """匹配所有已有副卡，不在第一个缺口提前返回；返回完整选卡和预留位置。"""
        occupied = set(forbidden) | {(main.row, main.column)}
        selected = [main]
        complete = True
        for star in self.stage_subs(main.card.star, occupied):
            if star is None:
                continue
            side = self._side(star, side_qualities(self.plan, main.card.star, star), occupied)
            if side is None:
                complete = False
            else:
                selected.append(side)
                occupied.add((side.row, side.column))
        return tuple(selected) if complete else None, frozenset(occupied)

    def _ready(self, mains, protected):
        """先执行依赖树中已齐的制备；其他组合只能补缺，不能继续扩张已齐的档位。"""
        for task in self.preparations.tasks:
            if task.selected is not None:
                level = self.plan["stages"][task.main.card.star]["clover_level"]
                if level:
                    try:
                        choose_clover(self.clovers, level, self.plan)
                    except RecognitionError as error:
                        return StopAction(str(error))
                return EnhanceAction(task.selected, "temporary")
        for main in mains:
            if (main.row, main.column) in protected:
                continue
            if self.preparations.tasks and main.card.star + 1 not in self.preparations.missing_stars:
                continue
            selected, _ = self._match(main, protected)
            if selected is None:
                continue
            level = self.plan["stages"][main.card.star]["clover_level"]
            if level:
                try:
                    choose_clover(self.clovers, level, self.plan)
                except RecognitionError as error:
                    return StopAction(str(error))
            return EnhanceAction(selected, "temporary" if protected else "material")
        return None

    def _build_batch(self, rows, protected, critical=False):
        """贪心合并有界候选，逐份占用共享资源；不为预测腾空借贷物理空间。

        Args:
            rows: 完整真实库存账本，包含已确认留槽主卡、成品占位和未开放格。
            protected: 逐层制备已分配的实物位置；只有所属任务可消耗它们。
            critical: 完整预测无法合批时只展开一步，仍使用同一新增额度。

        Returns:
            BatchPlan | None: 本轮合并的制作需求；无法完成一个合规段时不发半条需求。
                成功率只影响候选收益，不进入库存账本，不保证预计强化步骤成功。
        """
        ledger = DemandLedger(self, rows)
        remaining = self.plan["max_result_count"] - self.target_count
        seed_targets = []
        for star, qualities in self.preparations.unassigned:
            direct_pack = (hasattr(self, "_pack_stock") and set(qualities) >= {"good", "medium", "bad"}
                           and self._pack_stock(self.packs, star))
            direct_craft = any(self._recipe(name, star, "side") for name in self.plan["use_cards"]
                               if self.rules[name].quality in qualities)
            if star and "good" in qualities and not direct_pack and not direct_craft:
                seed_targets.append(star)
        seed_limit = len(seed_targets) if self.preparations.tasks else remaining
        reserved_ids = frozenset(row * 7 + column for row, column in protected)
        tasks = {task.main.row * 7 + task.main.column: task for task in self.preparations.tasks}
        for _ in range(MAX_FORECAST_STEPS):
            self.check_control()
            if ledger.final_attempts >= remaining or ledger.steps >= MAX_FORECAST_STEPS:
                break
            candidates = []
            # 同星/同绑定的普通好卡等价；制备任务各有实物归属，不能被另一卡面代表掉。
            representatives = {}
            for value in ledger.mains():
                task_identity = value.identity if value.identity in tasks else None
                representatives.setdefault((value.card.star, value.card.bound, task_identity), value)
            roots = list(representatives.values())
            seeds = [star for star in range(min(9, self.plan["enhancement_limit"] - 1), -1, -1)]
            focus = next(iter(ledger.mains()), None)
            for root in roots + seeds:
                if isinstance(root, int):
                    if ledger.seed_count >= seed_limit:
                        continue
                    if self.preparations.tasks and not any(root < star for star in seed_targets):
                        continue
                task = tasks.get(root.identity) if isinstance(root, PlannedCard) else None
                focused = isinstance(root, PlannedCard) and focus is not None and root.identity == focus.identity
                priority = 2 if focused else 1 if task is not None else 0
                if task is not None and not focused and root.card.star >= task.target_star:
                    continue
                if isinstance(root, PlannedCard) and root.identity in reserved_ids and not focused and task is None:
                    continue
                # 普通清库存候选不能制造/升级出本层已齐的档位；重点任务的递归补缺仍可使用它。
                if not focused and task is None and self.preparations.tasks:
                    star = root if isinstance(root, int) else root.card.star
                    if star + 1 in self.preparations.closed_stars or (
                            isinstance(root, int) and star in self.preparations.closed_stars):
                        continue
                branch = ledger.clone()
                try:
                    main = branch.craft(root, ("good",), "main") if isinstance(root, int) else branch.cards[root.identity]
                    if isinstance(root, int):
                        branch.seed_count += 1
                        # 香料直制的新主卡已经具备这段目标进度，不能只给从0星升级的路线计分。
                        branch.progress += (root / self.plan["enhancement_limit"]) ** 2
                except NoRoute:
                    continue
                if focused:
                    forbidden = frozenset()
                elif task is not None:
                    owned = frozenset(row * 7 + column for row, column in task.owned)
                    forbidden = reserved_ids - owned
                else:
                    forbidden = reserved_ids - {main.identity}
                forward_limit = 1 if critical else MAX_FORWARD_STEPS
                if task is not None and not focused:
                    forward_limit = min(forward_limit, task.target_star - main.card.star)
                for _forward in range(forward_limit):
                    try:
                        main, chance = branch.promote(main, forbidden)
                    except NoRoute:
                        break
                    # 超目标数量的预计产物不继续扩展；实际结果仍由每次确认后重新计数。
                    if branch.final_attempts > remaining:
                        break
                    delta = branch.score() - ledger.score()
                    old_used = branch.expected_old_sides - ledger.expected_old_sides
                    cleanup = ((branch.expected_sides + branch.expected_finished - branch.new_count) -
                               (ledger.expected_sides + ledger.expected_finished - ledger.new_count))
                    # 必要前置培养可以暂时增加库存，新增由整批配额限制，不要求每步立即净清库。
                    useful = True
                    if priority == 0 and self.preparations.tasks:
                        # 非任务分支只能真的疏通旧库存，不以新造主卡绕开补缺任务。
                        useful &= old_used > 0 and cleanup >= -1e-9
                        useful &= main.card.star not in self.preparations.closed_stars
                    if useful:
                        # 拥堵时比较每份新增/操作的疏通收益，避免“为吃更多旧卡”先造庞大的高星链。
                        pressure = min(1.0, ledger.initial_stock / MAX_USABLE_STOCK)
                        added = branch.new_count - ledger.new_count
                        steps = branch.steps - ledger.steps
                        candidates.append((priority,
                                           delta / (1 + pressure * (max(1, added) - 1 + steps * 0.5)), branch.clone()))
                    if main.identity not in branch.cards or chance == 0:
                        break
            if not candidates:
                break
            _priority, _score, chosen = max(candidates, key=lambda value: value[:2])
            # 模拟只用于合并缺口。没有新制卡需求时实际应由_ready执行，不能空循环推进假卡。
            if chosen.new_count == ledger.new_count:
                break
            ledger = chosen
            if critical:
                break
        if not ledger.jobs:
            if not critical and ledger.initial_stock < MAX_USABLE_STOCK and ledger.free:
                # 整链不能合批时缩短预测，避免因后续分支不可行而漏掉当前能推进的一步。
                return self._build_batch(rows, protected, critical=True)
            return None
        return BatchPlan(ledger.demands(), ledger.initial_stock, ledger.initial_stock + ledger.new_count, ledger.steps,
                         ledger.expected_sides + ledger.expected_finished - ledger.new_count, ledger.probability_unknown,
                         tuple(sorted({task.target_star for task in self.preparations.tasks})))

    def _preparation_root(self):
        """B以最高优先级库存主卡为根；A覆盖为唯一目标，不复制依赖分配算法。"""
        mains = self._mains()
        return mains[0] if mains else None

    def _build_preparation_batch(self, rows, protected):
        """完整高星链超过配额时，只制备其缺口的一段，不开放无归属的新主卡。

        Args:
            rows: 当前真实库存；预计强化消费不能增加本轮制作空位。
            protected: 已分配给当前依赖树的实物位置，其他分支不能借用。

        Returns:
            BatchPlan | None: 制卡后能立即形成合法前置强化的一段需求。
                超载也可准备必要前置，全部新增共用本批7张额度。
        """
        ledger = DemandLedger(self, rows)
        if not ledger.free:
            return None
        reserved = frozenset(row * 7 + column for row, column in protected)
        visited, checked = set(), set()
        budget = MAX_FORECAST_STEPS

        def has_ready_step(candidate):
            """只加入计划制造的原始卡，不加入模拟升级产物；原预留算法必须能选出下一步。"""
            trial = type(self)(self.plan, self.rules)
            trial.check_control = self.check_control
            trial.check_target_inventory(rows)
            trial.cards = list(self.cards)
            if hasattr(trial, "packs"):
                # 特殊1或2星副卡也会查询卡包库存；试排必须沿用已初始化的同一快照。
                trial.packs = self.packs
            empty_positions = ((row.index, column) for row in rows for column, card in enumerate(row.cells)
                               if card.kind == CellKind.EMPTY)
            for (name, star, recipe_index, spice_index), count in candidate.jobs.items():
                bound = recipe_index is None or ledger.recipes[recipe_index].bound or (
                    spice_index is not None and ledger.spices[spice_index].bound)
                if recipe_index is None:
                    # 只检验任意品质副卡能否接通实际前置步骤，不假定随机包会开出好卡主卡。
                    name = next((value for value in self.plan["use_cards"] if self.rules[value].quality == "bad"), None)
                    if name is None:
                        return False
                for _ in range(count):
                    row, column = next(empty_positions)
                    trial.cards.append(SelectedCard(row, column, CardInfo(CellKind.CARD, name + "-0", star, bool(bound))))
            trial.clovers = self.clovers
            root = trial._preparation_root()
            if root is None:
                return False
            trial.current_main = root.card.precise_name[:-2]
            trial.preparations = reserve_preparations(trial, root)
            return isinstance(trial._ready(trial._mains(), trial.preparations.protected), EnhanceAction)

        def segments(star, qualities, role, forbidden):
            """依用户路径向下找可完成的一段；同层副卡先全部预留，再追溯缺口。"""
            nonlocal budget
            self.check_control()
            key = star, tuple(qualities), role, forbidden
            if budget <= 0 or key in visited:
                return
            visited.add(key)
            budget -= 1
            branch = ledger.clone()
            try:
                value = branch.supply(star, qualities, role, forbidden)
            except NoRoute:
                pass
            else:
                if branch.jobs:
                    yield branch, star
                if role == "main" and not value.random_source and value.availability > 0:
                    # 缺少低档主卡时，需要连同它的副卡一起准备，单独造主卡不能接通任何操作。
                    # 仍只把原始获取需求交给执行层，不将预测升级产物作为已有卡。
                    ready_branch = branch.clone()
                    try:
                        ready_branch.promote(value, forbidden)
                    except NoRoute:
                        pass
                    else:
                        if ready_branch.jobs:
                            yield ready_branch, value.card.star + 1
            if not star or "good" not in qualities:
                return
            # 此缺口依赖的上一档强化本身必须有草；缺草不制造一堆无法继续的低星卡。
            level = self.plan["stages"][star - 1]["clover_level"]
            if level:
                try:
                    choose_clover(self.clovers, level, self.plan)
                except RecognitionError:
                    return
            mains = ledger.mains(star - 1, forbidden)
            if not mains:
                # 培养主卡不存在，先准备它；不能制造该档时继续向下追溯。
                yield from segments(star - 1, ("good",), "main", forbidden)
                return
            for main in mains:
                occupied = set(forbidden) | {main.identity}
                absent = []
                for side_star in ledger.stage_subs(main.card.star, occupied):
                    if side_star is None:
                        continue
                    side_quality = side_qualities(self.plan, main.card.star, side_star)
                    side = ledger.side(side_star, side_quality, occupied)
                    if side is None:
                        absent.append((side_star, side_quality))
                    else:
                        occupied.add(side.identity)
                for side_star, side_quality in absent:
                    yield from segments(side_star, side_quality, "side", frozenset(occupied))

        for task in self.preparations.tasks:
            if task.selected is not None:
                continue
            owned = frozenset(row * 7 + column for row, column in task.owned)
            # 上层需要的好卡尚未升级成功时，仍可一次补齐当前真实前置主卡的全部副卡。
            # 这里只准备一段；has_ready_step不加入预计升级产物，防止把未知结果传给父任务。
            branch = ledger.clone()
            main = branch.cards.get(task.main.row * 7 + task.main.column)
            if main is not None:
                try:
                    branch.promote(main, reserved - owned)
                except NoRoute:
                    pass
                else:
                    if branch.jobs and has_ready_step(branch):
                        return BatchPlan(branch.demands(), branch.initial_stock, branch.initial_stock + branch.new_count,
                                         branch.steps, branch.expected_sides + branch.expected_finished - branch.new_count,
                                         branch.probability_unknown,
                                         tuple(sorted({value.target_star for value in self.preparations.tasks})),
                                         task.main.card.star + 1)
            occupied = set(reserved - owned) | {task.main.row * 7 + task.main.column}
            absent = []
            for star in ledger.stage_subs(task.main.card.star, occupied):
                if star is None:
                    continue
                qualities = side_qualities(self.plan, task.main.card.star, star)
                side = ledger.side(star, qualities, occupied)
                if side is None:
                    absent.append((star, qualities))
                else:
                    occupied.add(side.identity)
            for star, qualities in absent:
                for branch, target in segments(star, qualities, "side", frozenset(occupied)):
                    signature = tuple(branch.jobs.items())
                    if signature in checked:
                        continue
                    checked.add(signature)
                    if not has_ready_step(branch):
                        continue
                    return BatchPlan(branch.demands(), branch.initial_stock, branch.initial_stock + branch.new_count,
                                     branch.steps, branch.expected_sides + branch.expected_finished - branch.new_count,
                                     branch.probability_unknown,
                                     tuple(sorted({value.target_star for value in self.preparations.tasks})), target)
        return None

    def observe_craft(self, action, result):
        """批次实际产量不足、配额被裁剪或材料不足时放弃后续预计需求，不重复补发旧批次。"""
        if (result.actual != action.count or getattr(result, "material_shortage", False) or result.warnings):
            self.pending.clear()
            self.log("[强卡测试] [批量规划] 实际产量/资源与预计批次不同，丢弃剩余需求，按真实背包重新规划。")

    def take_craft_round(self, first):
        """取出本轮独立制卡需求，不重新规划；同卡面同星级跨堆叠时分轮核算避免归属不明。"""
        actions, seen = [first], {(first.name, first.star)}
        while self.pending:
            action = self.pending[0]
            if not isinstance(action, CraftAction) or (action.name, action.star) in seen or action.name in self.blocked_recipes:
                break
            self.pending.pop(0)
            seen.add((action.name, action.star))
            actions.append(action)
        return tuple(actions)

    def next_action(self, rows, recipes, spices, clovers):
        """每次从真实快照查停止条件；批量清单仅返回制作需求，强化始终重新挑实物。"""
        stop = self.check_target_inventory(rows)
        if stop is not None:
            self.pending.clear()
            self.preparations = PreparationReservations()
            self.reserved_positions = frozenset()
            return stop
        if any(not item.empty and (item.name is None or type(item.count) is not int or item.count < 0 or
                                  type(item.bound) is not bool) for row in recipes for item in row.cells):
            raise RecognitionError("配方扫描存在名称、数量或绑定未知，不能规划批量制卡")
        self.recipes, self.spices, self.clovers = recipes, spices, clovers
        self.cards = [SelectedCard(row.index, column, card) for row in rows for column, card in enumerate(row.cells)
                      if not card_scope_reason(self.plan, card, self.rules)]
        while True:
            self.check_control()
            mains = self._mains()
            self._set_current_main(mains[0].card.precise_name[:-2] if mains else None)
            if self.pending:
                action = self.pending.pop(0)
                if isinstance(action, PackAction):
                    return action
                if action.name in self.blocked_recipes or not self._recipe(action.name, action.star, "side"):
                    self.pending.clear()
                else:
                    return self._choose_action(action)
            if not mains and not any(self._can_acquire_main(star) for star in
                                     range(min(9, self.plan["enhancement_limit"] - 1), -1, -1)):
                if self.policy == "bound_only" and not any(item.name in SPICE_LEVELS and item.bound is True and
                                                          type(item.count) is int and item.count >= 5 for item in spices):
                    return StopAction("没有可用的绑定香料启动/继续制作，且可培养的绑定低星库存已耗尽")
                return StopAction("可用好卡均无法继续制作，且可培养的低星库存已耗尽")
            protected = frozenset()
            self.preparations = PreparationReservations()
            if mains:
                # 草不足是中止条件，不为了清库存偷偷绕过用户选择的草。
                level = self.plan["stages"][mains[0].card.star]["clover_level"]
                if level:
                    try:
                        choose_clover(clovers, level, self.plan)
                    except RecognitionError as error:
                        return StopAction(str(error))
                selected, protected = self._match(mains[0])
                if selected is not None:
                    self.reserved_positions = protected
                    return self._choose_action(EnhanceAction(selected))
                self.preparations = reserve_preparations(self, mains[0])
                protected = self.preparations.protected
                signature = tuple((task.main.card.precise_name, task.main.card.star, task.target_star)
                                  for task in self.preparations.tasks)
                if signature != self._preparation_log:
                    self._preparation_log = signature
                    detail = "、".join(f"{task.main.card.precise_name} {task.main.card.star}星培养到{task.target_star}星"
                                      for task in self.preparations.tasks[:-1])
                    if detail:
                        self.log(f"[强卡测试] [路径预留] 为{mains[0].card.star}→{mains[0].card.star + 1}逐层补缺：{detail}；"
                                 "达到所需星级后留给上层使用，不继续升级。")
            self.reserved_positions = protected
            ready = self._ready(mains, protected)
            if ready is not None:
                return self._choose_action(ready)
            batch = self._build_batch(rows, protected)
            if batch is None:
                # 只有明确的前置制备可以调整分配次序；绝不全部解锁后盲做6→7、7→8。
                if mains:
                    deferred = reserve_preparations(self, mains[0], defer_later_sides=True)
                    self.preparations = deferred
                    ready = self._ready((), deferred.protected)
                    if isinstance(ready, EnhanceAction):
                        self.reserved_positions = deferred.protected
                        self.log("[强卡测试] [路径预留] 常规分配无法推进，先执行已齐的前置补缺；"
                                 "后续副卡按真实结果重新分配，不释放全部预留。")
                        return self._choose_action(ready)
                    if isinstance(ready, StopAction):
                        return ready
                    self.preparations = reserve_preparations(self, mains[0])
                batch = self._build_preparation_batch(rows, protected)
            if batch is None:
                if not backpack_space(rows)[1]:
                    return StopAction("背包没有已开放空位，且没有可执行的强化组合；请清理背包后再运行")
                if self.policy == "bound_only" and not any(item.name in SPICE_LEVELS and item.bound is True and
                                                           type(item.count) is int and item.count >= 5 for item in spices):
                    return StopAction("没有合规绑定香料继续强化，且当前库存缺口无法补齐，已停止")
                return StopAction("当前库存没有可执行的强化路径，且缺口无法在资源、空位及本轮新增额度内补齐；"
                                  "保留关键副卡，不继续扩张已齐的星级；请检查路径、资源或清理不适用库存")
            batch = self._prepare_retry_materials(rows, batch)
            if self.acquisition_remaining is None:
                self.acquisition_remaining = min(backpack_space(rows)[1],
                                                 max(MAX_USABLE_STOCK - batch.initial_stock, MAX_CONGESTED_BATCH))
            self.last_batch = batch
            if batch.partial_target is not None:
                self.log(f"[强卡测试] [分段制备] 完整副卡链无法在单轮配额内补齐，先制备其中的"
                         f"{batch.partial_target}星缺口；保留已有关键副卡，制卡后按真实库存继续。")
            self.pending = list(batch.demands)
            detail = "、".join(f"{action.star}星卡包×{action.count}" if isinstance(action, PackAction) else
                              f"{action.name}{action.star}星×{action.count}" for action in batch.demands)
            self.log(f"[强卡测试] [批量规划] {detail}；本轮共{sum(action.count for action in batch.demands)}张，"
                     f"制卡前库存{batch.initial_stock}、制作峰值{batch.peak_stock}；预计路径{batch.steps}步，"
                     f"预计净清理{batch.expected_cleanup:.2f}张（非实际产量）。")
            if batch.probability_unknown:
                self.log("[强卡测试] [批量规划] 部分副卡成功率未知，未套用好卡成功率，也未计其后续成功收益。")
