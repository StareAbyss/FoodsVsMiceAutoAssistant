"""A模式增量调度：唯一绑定目标为根，副卡继续使用B模式的批量制备和预留。"""

from function.card_enhancer.runtime.batch_planner import BatchBPlanner, BatchPlan, DemandLedger, NoRoute
from function.card_enhancer.runtime.b_planner import CraftAction, EnhanceAction, StopAction, validate_execution_plan
from function.card_enhancer.runtime.card_packs import PackAction
from function.card_enhancer.runtime.models import RecognitionError
from function.card_enhancer.runtime.pack_planner import PackSourceMixin
from function.card_enhancer.runtime.policy import (
    MAX_CONGESTED_BATCH, MAX_USABLE_STOCK, SelectedCard, backpack_space, card_scope_reason, choose_clover, side_qualities, validate_run,
)
from function.card_enhancer.runtime.preparation_reservations import PreparationReservations, reserve_preparations
from function.card_enhancer.runtime.reconciliation import compare_card_inventory
from function.card_enhancer.runtime.vision import SPICE_LEVELS
from function.card_enhancer.ui.stage_constraints import used_side_stars


class APlanner(PackSourceMixin, BatchBPlanner):
    """只培养已选择的目标卡；其他好卡仅升级到本次目标所需的副卡星级。"""

    plan_validator = staticmethod(validate_execution_plan)

    def __init__(self, plan, rules, log=lambda text: None):
        if plan["mode"] != "target_card_interrupt":
            raise ValueError("A调度器需要A模式方案")
        super().__init__(plan, rules, log)
        self.target = None

    @property
    def goal_reached(self):
        return self.target is not None and self.target.card.star >= self.plan["enhancement_limit"]

    @property
    def pack_star_limit(self):
        if self.target is None or self.goal_reached:
            return 0
        return min(9, max(used_side_stars(self.plan["stages"][self.target.card.star]["subs"])))

    def progress_text(self):
        star = "未扫描" if self.target is None else f"{self.target.card.star}星"
        return f"目标{self.plan['target_card']}：{star}，强化上限{self.plan['enhancement_limit']}星"

    def check_target_inventory(self, rows):
        """每次实际库存更新后重新查唯一绑定目标，降星也使旧的制作需求失效。

        Args:
            rows: 完整的逻辑库存；留槽目标仍计入其原位置。

        Returns:
            StopAction | None: 达到或超过上限时停止，不再准备副卡。

        Raises:
            RecognitionError: 目标缺失、同卡面重复、不绑定或属性无法确认。
        """
        validate_run(self.plan, rows, self.rules)
        compare_card_inventory(rows, rows)
        target = next(SelectedCard(row.index, column, card) for row in rows
                      for column, card in enumerate(row.cells) if card.precise_name == self.plan["target_card"])
        if self.target is not None and self.target.card.star != target.card.star:
            self.pending.clear()
            self.preparations = PreparationReservations()
            self.reserved_positions = frozenset()
        self.target = target
        self.target_count = int(self.goal_reached)
        return StopAction(self.progress_text() + "；目标已达到停止条件") if self.goal_reached else None

    def _preparation_root(self):
        return self.target

    def _ready(self, mains, protected):
        action = super()._ready(mains, protected)
        if isinstance(action, EnhanceAction) and action.selected[0].card.precise_name == self.plan["target_card"]:
            return EnhanceAction(action.selected, "target")
        return action

    def _choose_action(self, action):
        # 目标可以是转职卡；日志、执行核验使用完整卡面，不把它伪装成-0素材主卡。
        if isinstance(action, EnhanceAction) and action.main_role == "target":
            self.current_main = action.selected[0].card.precise_name.rsplit("-", 1)[0]
            return action
        return super()._choose_action(action)

    def _build_batch(self, rows, protected, critical=False):
        """只为目标的下一次强化补齐全部缺口，不预测目标成功后的下一轮需求。

        Args:
            rows: 真实库存，物理空位包含目标和所有不适用卡的占位。
            protected: 已预留的实物；同层已有副卡先全部分配，随后才补缺。
            critical: 与共用接口一致，本模式不额外开放制造配额。

        Returns:
            BatchPlan | None: 共用整轮新增额度的制作清单；不能补齐时走分段制备。
        """
        ledger = DemandLedger(self, rows)
        occupied = {self.target.row * 7 + self.target.column}
        absent = []
        for star in ledger.stage_subs(self.target.card.star, occupied):
            if star is None:
                continue
            qualities = side_qualities(self.plan, self.target.card.star, star)
            value = ledger.side(star, qualities, occupied)
            if value is None:
                absent.append((star, qualities))
            else:
                occupied.add(value.identity)
        try:
            for star, qualities in absent:
                value = ledger.supply(star, qualities, "side", frozenset(occupied))
                occupied.add(value.identity)
        except NoRoute:
            return None
        if not ledger.jobs:
            return None
        return BatchPlan(ledger.demands(), ledger.initial_stock, ledger.initial_stock + ledger.new_count,
                         ledger.steps, ledger.expected_sides - ledger.new_count, ledger.probability_unknown,
                         tuple(sorted({task.target_star for task in self.preparations.tasks})))

    def next_action(self, rows, recipes, spices, clovers):
        return self._next_action(rows, recipes, spices, clovers)

    def _next_action(self, rows, recipes, spices, clovers):
        """先做已齐的目标/前置强化；没有现成路径才制作，失败后依实际目标星级重算。"""
        stop = self.check_target_inventory(rows)
        if stop is not None:
            return stop
        if any(not item.empty and (item.name is None or type(item.count) is not int or item.count < 0 or
                                  type(item.bound) is not bool) for row in recipes for item in row.cells):
            raise RecognitionError("配方扫描存在名称、数量或绑定未知，不能规划批量制卡")
        self.recipes, self.spices, self.clovers = recipes, spices, clovers
        self.cards = [SelectedCard(row.index, column, card) for row in rows for column, card in enumerate(row.cells)
                      if card.precise_name != self.plan["target_card"] and
                      not card_scope_reason(self.plan, card, self.rules, self.target.card.star)]
        self.check_control()
        # 当前目标需要的草不足直接停止；不消耗资源去制造无法强化的副卡。
        level = self.plan["stages"][self.target.card.star]["clover_level"]
        if level:
            try:
                choose_clover(clovers, level, self.plan)
            except RecognitionError as error:
                return StopAction(str(error))
        self.preparations = reserve_preparations(self, self.target)
        self.reserved_positions = self.preparations.protected
        ready = self._ready(self._mains(), self.reserved_positions)
        # 目标卡已齐时立即执行。只有前置卡已齐时，先完成开包后核准的同批制卡。
        finish_crafts = (self.plan["use_card_packs"] and self.pending and
                          isinstance(self.pending[0], CraftAction) and isinstance(ready, EnhanceAction) and
                          ready.main_role == "temporary")
        if ready is not None and not finish_crafts:
            self.pending.clear()
            return self._choose_action(ready)
        if self.pending:
            action = self.pending.pop(0)
            if isinstance(action, PackAction):
                return action
            if action.name not in self.blocked_recipes and action.star <= self.pack_star_limit and self._recipe(action.name, action.star, "side"):
                return self._choose_action(action)
            self.pending.clear()
            if ready is not None:
                return self._choose_action(ready)
        batch = self._build_batch(rows, self.reserved_positions)
        if batch is None:
            deferred = reserve_preparations(self, self.target, defer_later_sides=True)
            self.preparations = deferred
            ready = self._ready((), deferred.protected)
            if ready is not None:
                self.reserved_positions = deferred.protected
                return self._choose_action(ready)
            self.preparations = reserve_preparations(self, self.target)
            batch = self._build_preparation_batch(rows, self.reserved_positions)
        if batch is None:
            if not backpack_space(rows)[1]:
                return StopAction("背包没有已开放空位，且目标副卡没有可执行的强化组合；请清理背包")
            if self.policy == "bound_only":
                if self.pack_star_limit == 0:
                    return StopAction("0星副卡不足；仅绑定模式不制造0星好卡，请补充已有0星副卡或允许使用0星中差卡")
                if not any(item.name in SPICE_LEVELS and SPICE_LEVELS[item.name] <= self.pack_star_limit and
                           item.bound is True and type(item.count) is int and item.count >= 5 for item in spices):
                    return StopAction("没有可用的绑定香料继续制作，且目标副卡库存不足，已停止")
            return StopAction("目标副卡缺口无法在当前资源、空位及本轮新增额度内补齐；保留已有副卡，已停止")
        batch = self._prepare_retry_materials(rows, batch)
        if self.acquisition_remaining is None:
            self.acquisition_remaining = min(backpack_space(rows)[1],
                                             max(MAX_USABLE_STOCK - batch.initial_stock, MAX_CONGESTED_BATCH))
        self.last_batch = batch
        self.pending = list(batch.demands)
        self.log("准备目标副卡：" + "、".join(f"{value.star}星卡包×{value.count}" if isinstance(value, PackAction) else
                                            f"{value.name} {value.star}星×{value.count}" for value in batch.demands))
        return self._choose_action(self.pending.pop(0))
