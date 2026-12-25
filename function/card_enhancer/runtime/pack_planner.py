"""随机卡包与香料共用批量需求账本，开包结果由实扫确定，不许诺卡面或品质。"""

from collections import Counter
from dataclasses import replace

from function.card_enhancer.runtime.b_planner import CraftAction, StopAction
from function.card_enhancer.runtime.batch_planner import BatchBPlanner, BatchPlan, DemandLedger, NoRoute, PlannedCard
from function.card_enhancer.runtime.card_packs import PACK_NAMES, PackAction
from function.card_enhancer.runtime.models import CardInfo, CellKind, RecognitionError
from function.card_enhancer.runtime.policy import (
    MAX_CONGESTED_BATCH, MAX_USABLE_STOCK, SelectedCard, backpack_space, batch_limit, choose_clover,
    side_qualities,
)
from function.card_enhancer.runtime.reconciliation import compare_card_inventory
from function.card_enhancer.ui.stage_constraints import SIDE_ONE_OR_TWO


STARTUP_PACK_LIMIT = 5
STARTUP_TOTAL_LIMIT = 21


class PackSourceMixin:
    """为A/B同一缺口规划提供优先随机来源，整批多档需求共用一份资源账本。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.packs = None
        self.startup_opened = 0
        self.startup_batch = False
        self.empty_pack_stars = set()

    def observe_enhancement(self):
        super().observe_enhancement()
        self.empty_pack_stars.clear()

    def observe_acquisition(self, actual):
        super().observe_acquisition(actual)
        if actual:
            self.empty_pack_stars.clear()
        if self.startup_batch:
            self.startup_opened += actual
        self.startup_batch = False

    @staticmethod
    def _bound_pack_count(packs, star):
        """汇总同星级所有绑定堆叠，缺少初始化或已知包数量未知不能当0。"""
        if packs is None:
            raise RecognitionError("[开卡包] 卡包库存未初始化，不使用猜测数量")
        items = [item for item in packs if not item.empty and item.name == PACK_NAMES[star]]
        if any(type(item.count) is not int or item.count < 0 or type(item.bound) is not bool for item in items):
            raise RecognitionError("[开卡包] 所需卡包数量或绑定未知")
        return sum(item.count for item in items if item.bound)

    def check_pack_inventory(self):
        """只在初始化和开包结算后检查实物余量，不把本轮跳过的档位视为耗尽。"""
        # A模式当前步骤的副卡上限会随主卡变化，后续步骤仍可能用到更高星的包。
        limit = min(9, self.plan["enhancement_limit"] - 1)
        if any(self._bound_pack_count(self.packs, star) for star in range(1, limit + 1)):
            return None
        self.pending.clear()
        return StopAction("本方案可用的卡包已全部耗尽，已中止卡包强卡。建议切换到效率更高的常规强卡模式。")

    def _pack_stock(self, packs, star):
        """只分配当前步骤允许使用且本轮未跳过的卡包。"""
        if star in self.empty_pack_stars or not self.plan["use_card_packs"] or self.policy == "unbound_only" or not 1 <= star <= self.pack_star_limit:
            return 0
        return self._bound_pack_count(packs, star)

    def _can_acquire_main(self, star):
        return bool(self._pack_stock(self.packs, star)) or super()._can_acquire_main(star)

    def acquisition_cards(self, rows):
        """未被当前路径用到的随机品质也占获取配额，不能灰显后反复借同一49预算开包。"""
        values = {(value.row, value.column): value for value in self.cards}
        if self.plan["use_card_packs"] and self.policy != "unbound_only":
            for row in rows:
                for column, card in enumerate(row.cells):
                    if (card.kind == CellKind.CARD and card.bound is True and card.precise_name is not None and
                            card.precise_name.endswith("-0") and card.precise_name[:-2] in self.plan["use_cards"] and
                            card.precise_name[:-2] in self.rules and type(card.star) is int and
                            1 <= card.star <= self.pack_star_limit and
                            card.precise_name != self.plan.get("target_card")):
                        values.setdefault((row.index, column), SelectedCard(row.index, column, card))
        return tuple(values.values())

    def plan_pack(self, ledger, star, qualities, role):
        """为缺口占用一个包、一个真实空位和同一批次的工作库存配额。

        Args:
            ledger: 候选计划的资源副本，包含制卡及开包共同的新增计数。
            star: 本次实际路径需要的星级，受闭合档位和当前目标约束。
            qualities: 此位置必须允许好、中、差三种品质，不能以随机包补仅限好卡的缺口。
            role: side为副卡缺口，startup为独立启动试取；main不接受随机来源。

        Returns:
            PlannedCard | None: 仅用于寻路的随机来源占位卡，或没有可分配的包。
                随机来源的成功率不套用好卡表，不把占位卡记成好卡主卡。
        """
        if role not in ("side", "startup") or not set(qualities) >= {"good", "medium", "bad"}:
            return None
        if not self._pack_stock(self.packs, star):
            return None
        stock = self._pack_stock(ledger.packs, star)
        names = [name for name in self.plan["use_cards"] if self.rules[name].quality in qualities]
        if not stock or not names or ledger.new_count >= ledger.limit:
            return None
        # 品质未知只作为任意品质副卡占位；新增包与制卡共用本轮空位及额度。
        pool_count = sum(count for (level, _quality), count in ledger.initial_pools.items() if level == star)
        pool_count += sum(count for (level, _quality), count in ledger.new_pools.items() if level == star)
        if not batch_limit(1, max(0, ledger.free - ledger.new_count), pool_count,
                           ledger.initial_stock + ledger.new_count, stock, batch_acquired=ledger.new_count):
            return None
        index = next(index for index, item in enumerate(ledger.packs) if not item.empty and
                     item.name == PACK_NAMES[star] and item.bound is True and item.count > 0)
        ledger.packs[index] = replace(ledger.packs[index], count=ledger.packs[index].count - 1)
        key = (None, star, None, None)
        ledger.jobs[key] = ledger.jobs.get(key, 0) + 1
        value = PlannedCard(ledger.next_identity, CardInfo(CellKind.CARD, None, star, True),
                            False, random_source=True)
        ledger.next_identity -= 1
        ledger.cards[value.identity] = value
        ledger.new_count += 1
        ledger.new_pools[(star, None)] += 1
        return value

    def _build_preparation_batch(self, rows, protected):
        """先补已有好卡的实际前置缺口；无好卡且不能定向制作时才有界试取随机主卡。

        Args:
            rows: 本轮实际七列库存，未知物品和成品仍占物理空间。
            protected: 高星依赖树已分配的实物位置，不因随机启动而释放。

        Returns:
            BatchPlan | None: 已有主卡的可执行前置需求，或最多5包的独立启动需求。
                无资源、空位或共享配额时不启动；随机启动不预测升级和成品。
        """
        batch = super()._build_preparation_batch(rows, protected)
        if batch is not None or self._mains():
            return batch
        can_craft_main = super()._can_acquire_main
        if any(can_craft_main(star) for star in range(min(9, self.plan["enhancement_limit"] - 1), -1, -1)):
            return None
        ledger = DemandLedger(self, rows)
        if ledger.initial_stock >= MAX_USABLE_STOCK or not ledger.free:
            return None
        for star in range(min(self.pack_star_limit, self.plan["enhancement_limit"] - 1), 0, -1):
            level = self.plan["stages"][star]["clover_level"]
            if level:
                try:
                    choose_clover(self.clovers, level, self.plan)
                except RecognitionError:
                    continue
            branch = ledger.clone()
            for _ in range(min(STARTUP_PACK_LIMIT, STARTUP_TOTAL_LIMIT - self.startup_opened)):
                if self.plan_pack(branch, star, ("good", "medium", "bad"), "startup") is None:
                    break
            if branch.jobs:
                # 无确定主卡的试开不能无限重复；独立累计限额不限制正常的副卡补缺。
                self.startup_batch = True
                self.log(f"[强卡测试] [卡包启动] 没有可培养好卡及定向制卡资源，试开{star}星卡包"
                         f"{branch.new_count}个；批末扫描后按实际品质继续，不保证获得好卡。")
                return BatchPlan(branch.demands(), branch.initial_stock, branch.initial_stock + branch.new_count,
                                 0, -float(branch.new_count), True)
        return None

    def take_pack_round(self, first):
        """合并本轮已预留的多档开包需求，一次出入合成屋；不额外凑满无需求档位。"""
        actions = [first]
        while self.pending and isinstance(self.pending[0], PackAction):
            actions.append(self.pending.pop(0))
        return tuple(actions)

    def observe_pack_round(self, actions, before, after, actual):
        """开包后核对原定星级和余量，只保留同批已分配的制卡需求，不复用卡片坐标。"""
        self.observe_acquisition(actual)
        if not self.pending:
            return
        requested = Counter()
        for action in actions:
            requested[action.star] += action.count
        remaining = sum(value.count for value in self.pending)
        if (actual != sum(requested.values()) or self.acquisition_remaining is None or
                remaining > min(self.acquisition_remaining, backpack_space(after)[1]) or
                any(not isinstance(value, CraftAction) for value in self.pending)):
            self.pending.clear()
            return
        # 包只承诺同星任意品质副卡。新增未知或少开时，旧清单失效，交回真实库存寻路。
        added = Counter()
        for item in compare_card_inventory(before, after).added:
            added[item.star] += item.count
        if added != requested:
            self.pending.clear()
        else:
            self.log(f"[批量规划] 开包星级与数量已核对，同批剩余制卡{remaining}张。")

    def _prepare_retry_materials(self, rows, batch):
        """有充足空位时，按主卡当前、升星及降星路径一起准备近期副卡。"""
        first_batch = not self.retry_materials_prepared
        batch = super()._prepare_retry_materials(rows, batch)
        if not first_batch or self.startup_batch or not self.plan["use_card_packs"] or not self.packs:
            return batch

        ledger = DemandLedger(self, rows)
        # 额外备料最多使用一半空位，并给后续确定缺口留两行工作库存。必要需求不受此软限制。
        ledger.limit = min(ledger.limit, ledger.free // 2,
                           MAX_USABLE_STOCK - 2 * MAX_CONGESTED_BATCH - ledger.initial_stock)
        if ledger.limit <= max(MAX_CONGESTED_BATCH, sum(job.count for job in batch.demands)):
            return batch
        if not ledger.reserve_demands(batch.demands):
            return batch
        original_count = ledger.new_count
        stages = self._nearby_stages(ledger)
        stock = Counter()
        for (star, _quality), count in (ledger.initial_pools + ledger.new_pools).items():
            stock[star] += count

        # 每档从近到远最多备6、4、2张副卡，多副卡路径按整组折算，避免高星三副卡一次囤18张。
        # 不同路径共用已有卡和本批新增，同一星级只补差额。
        for attempt in range(1, 7):
            for stage, sides, attempts in stages:
                if attempt > attempts or ledger.new_count >= ledger.limit:
                    continue
                level = self.plan["stages"][stage]["clover_level"]
                if level:
                    try:
                        choose_clover(self.clovers, level, self.plan, attempt)
                    except RecognitionError:
                        continue
                branch = ledger.clone()
                try:
                    for side, count in sides.items():
                        options = (1, 2) if side == SIDE_ONE_OR_TWO else (side,)
                        missing = attempt * count - sum(stock[star] for star in options)
                        for _ in range(missing):
                            star = next((s for s in options if self._pack_stock(branch.packs, s)), options[0])
                            qualities = side_qualities(self.plan, stage, star)
                            # 不投机制造高星主卡，也不借随机包满足仅限好卡的位置。
                            if not 1 <= star <= self.pack_star_limit or len(qualities) != 3:
                                raise NoRoute
                            branch.craft(star, qualities, "side")
                except NoRoute:
                    continue
                if branch.new_count > ledger.new_count:
                    for (star, _quality), count in (branch.new_pools - ledger.new_pools).items():
                        stock[star] += count
                    ledger = branch
        extra = ledger.new_count - original_count
        if not extra:
            return batch
        demands = ledger.demands()
        # 当前只缺制卡时，不为少量预计需求专程离开合成屋。
        if not any(isinstance(job, PackAction) for job in batch.demands) and sum(
                job.count for job in demands if isinstance(job, PackAction)) < MAX_CONGESTED_BATCH:
            return batch
        return replace(batch, demands=demands, peak_stock=batch.peak_stock + extra,
                       expected_cleanup=batch.expected_cleanup - extra)

    def _nearby_stages(self, ledger):
        """只沿实际主卡和定向制卡的路径向前后看两步，达到预留目标就停。"""
        tasks = self.preparations.tasks
        targets = {task.main.row * 7 + task.main.column: task.target_star for task in tasks}
        if tasks and self.plan["mode"] == "material_rotation":
            root = tasks[-1].main
            targets[root.row * 7 + root.column] = self.plan["enhancement_limit"]
        reserved = {row * 7 + col for row, col in self.preparations.protected}
        depths = {}
        for main in ledger.mains():
            if main.identity in reserved and main.identity not in targets:
                continue
            origin = main.card.star
            end = targets.get(main.identity, self.plan["enhancement_limit"])
            # A只为确有多步缺口的前置主卡合批，目标本身随每次强化结果重算。
            if self.plan["mode"] == "target_card_interrupt" and (main.identity not in targets or end <= origin + 1):
                continue
            lowest = max(5, origin - 2) if origin >= 6 else origin
            for stage in range(max(3, lowest), min(end, origin + 3)):
                if stage > origin and stage + 1 in self.preparations.closed_stars:
                    break
                depths[stage] = min(depths.get(stage, 3), abs(stage - origin))
        stages = []
        for stage, depth in sorted(depths.items(), key=lambda entry: (entry[1], -entry[0])):
            sides = Counter(side for side in self.plan["stages"][stage]["subs"] if side is not None)
            if sides:
                stages.append((stage, sides, (6 - 2 * depth) // sides.total()))
        return stages


class PackBPlanner(PackSourceMixin, BatchBPlanner):
    """库存可强化先强化；缺口由共用批量规划优先分配卡包，再分配制卡资源。"""
