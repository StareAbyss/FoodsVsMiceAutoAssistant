"""多档制卡的一轮执行；各次提交仍确认结果，最后只扫描一次真实卡片背包。"""

from collections import Counter
from dataclasses import dataclass

from function.card_enhancer.runtime.inventory_cache import InventoryCache
from function.card_enhancer.runtime.models import ButtonKind, RecognitionError, RuntimeStopped, SubmissionTimedOut
from function.card_enhancer.runtime.policy import MAX_CONGESTED_BATCH, MAX_USABLE_STOCK, backpack_space, batch_limit, usable_material_cards, validate_crafting
from function.card_enhancer.runtime.reconciliation import compare_card_inventory, compare_item_inventory


@dataclass(frozen=True)
class CraftRoundResult:
    """各档实际产量共用同一次最终扫描；未执行的剩余需求不生成虚假结果。"""
    results: tuple
    inventory_after: tuple
    recipes_after: tuple
    spices_after: tuple


class CraftRoundRuntimeMixin:
    """共享制作页、槽位和资源预算，不在各档之间切回强化页扫描。"""

    def craft_round(self, actions, policy, plan, rules, on_segment=lambda action: None):
        """连续制作多种卡面/星级，最后按真实新增统一结算配方及香料。

        Args:
            actions: 已规划的CraftAction序列，同一轮的卡面和星级组合不得重复。
            policy: 本次绑定策略，不在切换制作档位时改变。
            plan: 本次实际强卡方案，用于保护目标与限制可制造卡片。
            rules: 已校对的卡片、配方及品质映射。
            on_segment: 合规配额确认后、开始该档制作前的回调，用于日志/展示与配方游标。

        Returns:
            CraftRoundResult: 已执行档位的实际结果，以及唯一最终扫描和资源账本。

        Raises:
            RecognitionError: 配额、身份、资源或实际新增不能唯一核对。
            RuntimeStopped: 未知提交结果原地停止；不清槽、不重发消费操作。
        """
        from function.card_enhancer.runtime.workbench import CraftResult

        actions = tuple(actions)
        if (self.inventory_cache is None or not actions or
                len({(action.name, action.star) for action in actions}) != len(actions)):
            raise RecognitionError("[强卡测试] [一轮制作] 需要完整账本及不重复的卡面/星级需求")
        if getattr(self, "_craft_resource_cache", None) is not None:
            raise RecognitionError("[强卡测试] [一轮制作] 上一轮尚未完成核对")
        cache = self.inventory_cache
        before_rows, recipes_before, spices_before = cache.cards, cache.recipes, cache.spices
        for action in actions:
            if type(action.count) is not int or action.count <= 0:
                raise RecognitionError("[强卡测试] [一轮制作] 制卡需求必须是正整数")
            validate_crafting(plan, before_rows, rules[action.name], action.star, policy, rules)

        self._check_crafting_start()
        _, free = backpack_space(before_rows)
        usable = usable_material_cards(plan, before_rows, rules)
        pools = Counter((card.star, rules[card.precise_name[:-2]].quality) for card in usable)
        round_limit = max(MAX_CONGESTED_BATCH, MAX_USABLE_STOCK - len(usable))
        reserved = 0
        segments = []
        # 提交数只作本批资源/空位的保守上界；实际数量只在轮末实扫后结算，不发布预算。
        budget = InventoryCache(before_rows, recipes_before, spices_before, cache.clovers)
        recipe_ids = list(range(sum(len(row.cells) for row in recipes_before)))
        spice_ids = list(range(len(spices_before)))
        self._craft_resource_cache = budget
        try:
            self.clear_production_slots()
            for action in actions:
                control = getattr(self, "run_control", None)
                if control is not None and control.requested.is_set():
                    break
                if reserved >= min(free, round_limit):
                    break
                rule = rules[action.name]
                self.select_recipe(rule.recipe_name, policy, budget.recipes)
                self.select_spice(action.star, policy)
                recipe = self._selected_recipe[2]
                spice = self._selected_bar_item[2] if action.star else None
                recipe_position = [item for row in budget.recipes for item in row.cells].index(recipe)
                spice_position = budget.spices.index(spice) if spice is not None else None
                recipe_id = recipe_ids[recipe_position]
                spice_id = spice_ids[spice_position] if spice_position is not None else None
                bound = bool(recipe.bound or (spice is not None and spice.bound))
                permitted = batch_limit(action.count, max(0, free - reserved), pools[action.star, rule.quality],
                                        len(usable) + reserved, recipe.count, spice.count if spice else None,
                                        plan["mode"], batch_acquired=reserved)
                # 可以跨档合批，但本轮共享新增额度，不借未来强化预计腾出的空位。
                permitted = min(permitted, max(0, round_limit - reserved))
                if not permitted:
                    if not segments:
                        raise RecognitionError("[强卡测试] [一轮制作] 无合规空位、资源或制作配额")
                    break
                on_segment(action)
                state = self._wait_production_ready(rule, action.star, policy, allow_disabled=True)
                attempted = 0
                disabled = state.button == ButtonKind.DISABLED
                for _ in range(permitted if not disabled else 0):
                    if control is not None and control.requested.is_set():
                        break
                    try:
                        state = self._submit_production_once(rule, action.star, policy, prepared=True)
                    except SubmissionTimedOut:
                        raise
                    except RuntimeStopped:
                        if control is None or not control.requested.is_set() or self.stop_event.is_set() or not segments and not attempted:
                            raise
                        break
                    attempted += 1
                    if state.button == ButtonKind.DISABLED:
                        disabled = True
                        break
                    if state.button == ButtonKind.UNKNOWN:
                        raise RecognitionError("[强卡测试] [一轮制作] 制作后按钮未知，不当作材料不足")
                    if state.recipe.empty or action.star > 0 and state.spice.empty:
                        break
                segments.append((action, recipe, spice, bound, permitted, attempted, disabled, recipe_id, spice_id))
                budget.crafted(before_rows, recipe, spice, attempted)
                if attempted == recipe.count:
                    recipe_ids.pop(recipe_position)
                if spice is not None and attempted * 5 == spice.count:
                    spice_ids.pop(spice_position)
                reserved += permitted
                pools[action.star, rule.quality] += permitted
                exhausted_budget = attempted >= recipe.count or spice is not None and attempted * 5 >= spice.count
                exhausted_slot = state.recipe.empty or action.star > 0 and state.spice.empty
                # 预计耗尽时少产可能使实际堆叠仍在；本轮到此复扫，禁止按预计删除后的坐标换资源。
                if disabled or exhausted_budget or exhausted_slot or attempted != action.count or permitted != action.count:
                    break
            self.clear_production_slots()
            after_rows = self.scan_cards() if any(segment[5] for segment in segments) or self._cards_need_rescan else before_rows
            difference = compare_card_inventory(before_rows, after_rows)
            allowed = {(segment[0].name + "-0", segment[0].star, segment[3]) for segment in segments}
            added = Counter({(value.precise_name, value.star, value.bound): value.count for value in difference.added})
            if (difference.after_count - difference.before_count != sum(added.values()) or
                    difference.removed or any(key not in allowed for key in added)):
                self.stop_event.set()
                raise RuntimeStopped("[强卡测试] [一轮制作复核] 新增卡面、星级或绑定异常，不继续扣账")

            # 在私有账本上按实际新增核算全部档位；任何资源扣减异常都不提交半份账本。
            settled = InventoryCache(before_rows, recipes_before, spices_before, cache.clovers)
            recipe_ids = list(range(sum(len(row.cells) for row in recipes_before)))
            spice_ids = list(range(len(spices_before)))
            results = []
            _, after_free = backpack_space(after_rows)
            for action, _recipe, _spice, bound, permitted, attempted, disabled, recipe_id, spice_id in segments:
                # 源堆叠用本轮固定编号定位，不靠同名同绑定或预计剩余数量猜；少产时也不会扣错堆叠。
                if recipe_id not in recipe_ids or spice_id is not None and spice_id not in spice_ids:
                    self.stop_event.set()
                    raise RuntimeStopped("[强卡测试] [一轮制作复核] 实际消耗与后续所选资源堆叠冲突")
                recipe_position = recipe_ids.index(recipe_id)
                spice_position = spice_ids.index(spice_id) if spice_id is not None else None
                recipe = [item for row in settled.recipes for item in row.cells][recipe_position]
                spice = settled.spices[spice_position] if spice_position is not None else None
                actual = added[action.name + "-0", action.star, bound]
                old_recipes, old_spices = settled.recipes, settled.spices
                settled.crafted(after_rows, recipe, spice, actual, recipe_position, spice_position)
                if actual == recipe.count:
                    recipe_ids.pop(recipe_position)
                if spice is not None and actual * 5 == spice.count:
                    spice_ids.pop(spice_position)
                material_shortage = (disabled and after_free > 0 and recipe.count > actual and
                                     (spice is None or spice.count - actual * 5 >= 5))
                # 某档点击全部被吞时，其他档仍可结算。零产档扣零份，交给规划器按实物重算。
                if attempted and not added and not material_shortage:
                    self._unconfirmed_craft_round()
                results.append(CraftResult(action.count, permitted, attempted, actual, difference,
                                           old_recipes, settled.recipes, old_spices, settled.spices, after_rows,
                                           compare_item_inventory(old_recipes, settled.recipes, (recipe.name,)),
                                           compare_item_inventory(old_spices, settled.spices, (spice.name,) if spice else ()),
                                           before_rows, (), material_shortage))
            cache.cards, cache.recipes, cache.spices = after_rows, settled.recipes, settled.spices
            self._publish_inventory_cache(craft=True)
            self.save_workbench_evidence("craft_round_inventory_verified")
            return CraftRoundResult(tuple(results), cache.cards, cache.recipes, cache.spices)
        finally:
            self._craft_resource_cache = None
