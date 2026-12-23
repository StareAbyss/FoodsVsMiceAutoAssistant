"""制作台与道具的单步执行；复用原运行器的FAA传输，不启动A/B调度循环。"""

import os
import time
from collections import Counter
from dataclasses import dataclass

import cv2

from function.card_enhancer.runtime.models import (
    ButtonKind, CardInfo, CellKind, InventoryRow, ItemInfo, PageKind, PopupKind, RecognitionError, RuntimeStopped,
    SUBMISSION_TIMEOUT, SubmissionTimedOut, SubmissionUnconfirmed,
)
from function.card_enhancer.runtime.inventory_cache import InventoryCache, enhanced_main_selection
from function.card_enhancer.runtime.execution_rounds import CraftRoundRuntimeMixin
from function.card_enhancer.runtime.enhancement_timing import POLL_INTERVAL, PLACEMENT_TIMEOUT, VIEW_TIMEOUT, RESULT_SETTLE_DELAY
from function.card_enhancer.runtime.policy import (
    CLOVER_NAMES, backpack_space, batch_limit, binding_allowed, card_scope_reason, check_policy, choose_clover, choose_item,
    validate_crafting, validate_enhancement,
)
from function.card_enhancer.runtime.reconciliation import InventoryDifference, ItemDifference, compare_card_inventory, compare_item_inventory
from function.card_enhancer.runtime.vision import CLOVER_ORIGIN, RECIPE_ORIGIN, SPICE_LEVELS, SPICE_ORIGIN


# 卡顿时制作按钮可能尚未恢复。制卡前后都要求连续灰色，才把该配方判为不可制作。
DISABLED_CHECKS = 12


@dataclass(frozen=True)
class CraftResult:
    """actual来自制卡后完整背包；建账时资源按实际产量扣减，独立诊断则复扫资源。"""
    requested: int
    permitted: int
    attempted: int
    actual: int
    cards: InventoryDifference
    recipes_before: tuple
    recipes_after: tuple
    spices_before: tuple
    spices_after: tuple
    inventory_after: tuple[InventoryRow, ...]
    recipe_difference: ItemDifference
    spice_difference: ItemDifference
    inventory_before: tuple[InventoryRow, ...]
    warnings: tuple[str, ...]
    material_shortage: bool = False


@dataclass(frozen=True)
class EnhancementResult:
    """一次合法且稳定的工作台结果；建账时按已选格更新，独立诊断则全扫核对。"""
    before_main: CardInfo
    after_main: CardInfo
    success: bool
    cards: InventoryDifference
    clovers: ItemDifference
    inventory_before: tuple[InventoryRow, ...]
    inventory_after: tuple[InventoryRow, ...]
    warnings: tuple[str, ...]
    clovers_after: tuple[ItemInfo, ...] = ()


class WorkbenchRuntimeMixin(CraftRoundRuntimeMixin):
    """依赖SynthesisRuntime的截图、页面、停止事件和已有完整背包扫描。"""

    def initialize_inventory_cache(self, cards, recipes, spices, clovers):
        """每次开始运行或刷新后用完整扫描建账；独立单步诊断未建账时保留全扫路径。"""
        compare_card_inventory(cards, cards)
        self.inventory_cache = InventoryCache(cards, recipes, spices, clovers)
        self._retained_main = None
        self._cards_need_rescan = False

    def _check_crafting_start(self):
        """核对制卡前槽位；刚重进已确认空工作台时不额外切回强化页。

        此分支只免除重复切页，不免除放配方/香料核对及单次提交结果等待。
        """
        self.release_retained_main()
        if getattr(self, "_cards_need_rescan", False):
            self._observation(PageKind.PRODUCE)
        else:
            self.goto_page(PageKind.ENHANCE)
            if any(card.kind != CellKind.EMPTY for card in self.read_slots()) or not self.read_clover().empty:
                raise RecognitionError("[强卡测试] [制作] 开始前须取回全部卡片和四叶草")

    def release_retained_main(self):
        """仅取回本次已确认结果的留槽主卡；未知提交结果不走这条收尾路径。"""
        retained = getattr(self, "_retained_main", None)
        if retained is not None:
            self.take_back_cards(confirmed_result=retained[1])
            self._retained_main = None

    def _publish_inventory_cache(self, *, craft=False, selected=None):
        """展示适配器覆写此接口，不为了UI额外扫描或影响执行结果。"""

    def save_workbench_evidence(self, label, image=None, *, force=False):
        """按运行开关保存复盘图；异常证据可强制保存，关闭过程图时不额外截图或编码。

        仍保存文本日志/CSV；启用图像时写失败保留原停止语义，不悄悄丢失复盘记录。
        """
        if self.evidence_dir and (getattr(self, "save_process_images", True) or force):
            image = self._capture() if image is None else image
            os.makedirs(self.evidence_dir, exist_ok=True)
            cv2.imencode(".png", image)[1].tofile(os.path.join(self.evidence_dir, f"{time.time_ns()}_{label}.png"))

    def read_production(self):
        """只读取当前制作台，禁止有弹窗时读取背后的物品作为可操作状态。"""
        def observe(image):
            state = self.vision.production_state(image)
            if (any(not item.empty and (not item.name or type(item.bound) is not bool)
                    for item in (state.recipe, state.spice))):
                return None
            self._production_observation = (image, state)
            return state

        return self._wait_visual(observe, page=PageKind.PRODUCE, timeout=VIEW_TIMEOUT,
                                 message="[强卡测试] [制作台] 槽位或按钮持续未知")

    def read_clover(self):
        """读取强化草槽，未知占用不当作不使用。"""
        def observe(image):
            item = self.vision.recognize_item_slot(image, "clover")
            return item if item.empty or item.name and type(item.bound) is bool else None

        return self._wait_visual(observe, page=PageKind.ENHANCE, timeout=PLACEMENT_TIMEOUT,
                                 message="[强卡测试] [四叶草槽] 占用持续未知")

    def _stable_item_bar(self, mode, changed_from=None, timeout=3.0):
        """等待十格物品栏稳定；包含全部2×2绑定区域与数量，不比较外侧悬停框。"""
        page = PageKind.PRODUCE if mode == "spice" else PageKind.ENHANCE
        previous = None

        def observe(image):
            nonlocal previous
            items, signatures = [], []
            for index in range(10):
                x = 33 + index * 49
                items.append(self.vision.recognize_item(image, (x, 526), mode))
                block = image[526:575, x:x + 49, :3]
                signatures.append(b"".join((block[5:33, 5:41].tobytes(), block[34:42, 9:45].tobytes(),
                                            block[33:35, 2:4].tobytes())))
            def disabled(y):
                """沿用FAA实测的箭头灰色边界，不用物品名相同推测到底。"""
                pixel = image[y, 532, :3].astype(int)
                return int(pixel.max() - pixel.min()) <= 5 and int(pixel.max()) > 40
            signatures = tuple(signatures)
            if any(item.name is not None and (type(item.count) is not int or type(item.bound) is not bool)
                   for item in items):
                previous = None
                return None
            key = (signatures, disabled(539), disabled(564))
            if key == previous and (changed_from is None or signatures != changed_from):
                return image, tuple(items), signatures, key[1], key[2]
            previous = key
            return None

        def reset_stability():
            nonlocal previous
            previous = None

        return self._wait_visual(observe, page=page, timeout=timeout,
                                 message="[强卡测试] [物品栏] 未稳定或点击后没有单格移动",
                                 on_unready=reset_stability)

    def _top_item_bar(self, mode, max_steps=100):
        """返回物品栏实际开头；缺少边界时不把当前十格当完整物品库存。"""
        for _ in range(max_steps):
            observation = self._stable_item_bar(mode)
            if observation[3]:
                return observation
            self._click(532, 539)
            self._stable_item_bar(mode, changed_from=observation[2])
        raise RecognitionError("[强卡测试] [物品栏] 无法回到开头")

    def scan_item_bar(self, mode, max_steps=100):
        """扫描香料或四叶草全部堆叠，九格重合校对，未知占用不丢失。"""
        if mode not in ("spice", "clover"):
            raise ValueError("仅支持香料与四叶草")
        self.goto_page(PageKind.PRODUCE if mode == "spice" else PageKind.ENHANCE)
        image, current, signatures, _, at_end = self._top_item_bar(mode, max_steps)
        items = list(current)
        for _ in range(max_steps):
            if at_end:
                return tuple(item for item in items if not item.empty)
            self._click(532, 564)
            image, current, following, _, at_end = self._stable_item_bar(mode, changed_from=signatures)
            if following[:9] != signatures[1:]:
                raise RecognitionError("[强卡测试] [物品栏] 相邻九格不同，拒绝重复或漏计")
            items.append(current[-1])
            signatures = following
        raise RecognitionError("[强卡测试] [物品栏] 超过翻动上限，未返回部分库存")

    def scan_clovers(self, max_steps=100):
        """完整读取四叶草种类、数量及绑定，同名不同堆叠不合并。"""
        return self.scan_item_bar("clover", max_steps)

    def _clear_item_slot(self, mode, timeout=3.0):
        """只点击当前占用的道具槽一次，确认清空后才允许换其他道具。"""
        page = PageKind.ENHANCE if mode == "clover" else PageKind.PRODUCE
        def readable(image):
            item = self.vision.recognize_item_slot(image, mode)
            return item if item.empty or item.name and type(item.bound) is bool else None

        item = self._wait_visual(readable, page=page, timeout=timeout,
                                 message=f"[强卡测试] [取回] {mode}槽占用未知，不盲点")
        if item.empty:
            return
        self._prepared_inventory = None
        x, y = {"clover": CLOVER_ORIGIN, "spice": SPICE_ORIGIN, "recipe": RECIPE_ORIGIN}[mode]
        self._click(x + 24, y + 24)
        self._wait_visual(lambda image: True if self.vision.recognize_item_slot(image, mode).empty else None,
                          page=page, timeout=timeout, message=f"[强卡测试] [取回] {mode}槽未清空，不继续放置")

    def clear_production_slots(self):
        """清空香料和配方，不消耗道具；材料随配方撤下。"""
        self.goto_page(PageKind.PRODUCE)
        self._clear_item_slot("spice")
        self._clear_item_slot("recipe")

    def select_recipe(self, name, policy="bound_only", recipes=None):
        """复用本轮配方段直接定位，点击前复核；独立调用没有快照时才扫描。

        recipes可传制作前刚刚读取的快照，减少同一批制作里重复扫描。
        同轮重新取用的配方允许因服务器吞操作而少扣，仍按原格核对名称、绑定和数量范围。
        """
        check_policy(policy)
        self.goto_page(PageKind.PRODUCE)
        rows = self.scan_recipes() if recipes is None else recipes
        candidates = [(row.index, column, item) for row in rows for column, item in enumerate(row.cells)
                      if item.name == name and type(item.count) is int and item.count > 0 and type(item.bound) is bool
                      and (policy != "unbound_only" or not item.bound)]
        if not candidates:
            raise RecognitionError(f"[强卡测试] [配方] 找不到可用的{name}")
        row_index, column, expected = candidates[0]
        previous = getattr(self, "_selected_recipe", None)
        budget = self._craft_resource_cache
        if budget is not None and previous is not None:
            x, y, original = previous
            if (original.name == expected.name and original.bound == expected.bound and
                    original.count - getattr(self, "_recipe_confirmed", 0) == expected.count):
                def readable_recipe(image):
                    state = self.vision.production_state(image)
                    slot = state.recipe
                    return state if slot.empty or slot.name and type(slot.bound) is bool else None

                state = self._wait_visual(readable_recipe, page=PageKind.PRODUCE, timeout=PLACEMENT_TIMEOUT,
                                          message="[强卡测试] [配方] 留槽配方身份持续未知")
                slot = state.recipe
                # 批内数量只是提交预算，少产时实物数量可能更大；不在复用时逐张读数字。
                if slot.name == expected.name and slot.bound == expected.bound:
                    self._selected_recipe, self._recipe_confirmed = (x, y, expected), 0
                    return state
        self._clear_item_slot("recipe")
        self._selected_recipe = None
        row, image = self._locate_grid_row("recipe", row_index)
        count_limit = expected.count
        if budget is not None and rows is budget.recipes:
            # 预计耗尽任一堆叠就会结束本轮，因此这里仍可按原行列取上限，不能借用同名的另一堆。
            initial = self.inventory_cache.recipes[row_index].cells[column]
            if (initial.name != expected.name or initial.bound is not expected.bound or initial.empty
                    or type(initial.count) is not int or initial.count < expected.count):
                raise RecognitionError("[强卡测试] [配方] 本轮预算与原格配方不符，不点击旧位置")
            count_limit = initial.count
        row, image = self._confirm_grid_cell("recipe", row_index, column, expected, row, image,
                                             recipe_count_limit=count_limit)
        self._click(559 + column * 49 + 24, row.top + 24)
        def observe(image):
            state = self.vision.production_state(image)
            if state.recipe.name == expected.name and state.recipe.bound == expected.bound:
                self._selected_recipe = (559 + column * 49, row.top, expected)
                self._recipe_confirmed = 0
                self._production_observation = (image, state)
                return state
            return None

        return self._wait_visual(observe, page=PageKind.PRODUCE, timeout=PLACEMENT_TIMEOUT,
                                 message="[强卡测试] [配方] 放入制作台后身份不匹配")

    def _select_bar_item(self, mode, name, policy, minimum):
        """从初始化账本挑堆叠并局部核对；未建账的独立调用才先完整扫描。"""
        self._clear_item_slot(mode)
        if name is None:
            return ItemInfo(None, None, None, True)
        cache = getattr(self, "_craft_resource_cache", None) or self.inventory_cache
        items = (cache.clovers if mode == "clover" else cache.spices) if cache is not None else self.scan_item_bar(mode)
        expected = choose_item(items, name, policy, mode, minimum)
        expected_index, view_start = items.index(expected), 0
        count_limit = expected.count
        if mode == "spice" and self._craft_resource_cache is not None:
            # 本轮任一堆预计耗尽即停止换档，因此原位置仍有效。同名其他堆的余量不能借用。
            initial = self.inventory_cache.spices[expected_index]
            if (initial.empty or initial.name != expected.name or initial.bound is not expected.bound
                    or type(initial.count) is not int or initial.count < expected.count):
                raise RecognitionError("[强卡测试] [香料] 本轮预算与原格香料不符，不点击旧位置")
            count_limit = initial.count
        image, current, signatures, _, at_end = self._top_item_bar(mode)
        for _ in range(100):
            for index, item in enumerate(current):
                same_source = view_start + index == expected_index
                if (same_source and not item.empty and item.name == expected.name and item.bound is expected.bound
                        and type(item.count) is int and expected.count <= item.count <= count_limit):
                    self._prepared_inventory = None
                    self._click(33 + index * 49 + 24, 550)
                    def observe(image):
                        actual = self.vision.recognize_item_slot(image, mode)
                        if not actual.empty and actual.name == expected.name and actual.bound == expected.bound:
                            self._selected_bar_item = (mode, 33 + index * 49, expected)
                            return actual
                        return None

                    return self._wait_visual(observe, page=PageKind.PRODUCE if mode == "spice" else PageKind.ENHANCE,
                                             timeout=PLACEMENT_TIMEOUT,
                                             message=f"[强卡测试] [道具] {name}放入后身份或数量不同")
            if at_end:
                break
            self._click(532, 564)
            image, current, following, _, at_end = self._stable_item_bar(mode, changed_from=signatures)
            if following[:9] != signatures[1:]:
                raise RecognitionError("[强卡测试] [道具] 放置前翻页校对失败")
            signatures = following
            view_start += 1
        raise RecognitionError("[强卡测试] [道具] 扫描后物品发生变化，未放入")

    def select_spice(self, star, policy):
        """0星必须取下旧香料；1～9星只能放对应合格香料，数量至少5份。"""
        if type(star) is not int or not 0 <= star <= 9:
            raise ValueError("只能直接制作0～9星")
        check_policy(policy)
        self.goto_page(PageKind.PRODUCE)
        return self._select_bar_item("spice", next((name for name, level in SPICE_LEVELS.items() if level == star), None), policy, 5)

    def select_clover(self, level, policy):
        """不使用时清空草槽，否则严格选择指定草。"""
        if type(level) is not int or not 0 <= level <= 11:
            raise ValueError("四叶草档位必须为0～11")
        check_policy(policy)
        self.goto_page(PageKind.ENHANCE)
        return self._select_bar_item("clover", CLOVER_NAMES.get(level), policy, 1)

    def _wait_production_ready(self, rule, star, policy, timeout=3.0, allow_disabled=False):
        """核对配方、香料、材料名字和制作按钮；按钮灰不能单独推断某种材料耗尽。"""
        disabled_count = 0
        if not getattr(self, "_selected_recipe", None):
            raise RecognitionError("[强卡测试] [制作] 配方身份或余量无法确认")
        x, y, expected_recipe = self._selected_recipe
        if policy == "unbound_only" and expected_recipe.bound is not False:
            raise RecognitionError("[强卡测试] [制作] 仅不绑制作台混入绑定或绑定未知材料")

        def observe(image):
            nonlocal disabled_count
            state = self.vision.production_state(image)
            self._production_observation = (image, state)
            if state.recipe.name != rule.recipe_name or state.recipe.bound != expected_recipe.bound:
                disabled_count = 0
                return None
            if star == 0:
                if not state.spice.empty:
                    disabled_count = 0
                    return None
            elif state.spice.name != next(name for name, level in SPICE_LEVELS.items() if level == star) or not binding_allowed(policy, state.spice.bound, "spice"):
                disabled_count = 0
                return None
            actual_materials = tuple(item.name for item in state.materials if not item.empty)
            if Counter(actual_materials) != Counter(rule.ingredient_names):
                disabled_count = 0
                return None
            # 材料预览只显示图案，不显示库存数量/绑定；可用性由按钮确认，不伪造这些字段。
            if state.button == ButtonKind.READY:
                return state
            disabled_count = disabled_count + 1 if state.button == ButtonKind.DISABLED else 0
            if allow_disabled and disabled_count >= DISABLED_CHECKS:
                return state
            return None

        def reset_disabled():
            nonlocal disabled_count
            disabled_count = 0

        return self._wait_visual(observe, page=PageKind.PRODUCE, timeout=timeout,
                                 message="[强卡测试] [制作] 配方、香料或材料显示及按钮不满足制作条件；不擅自判定配方永久耗尽",
                                 evidence="craft_conditions_rejected", on_unready=reset_disabled)

    def probe_crafting(self, rule, star, policy, recipes):
        """只放配方/香料检查真实按钮；已识别灰按钮与未知/错误状态严格区分。"""
        self.clear_production_slots()
        self.select_recipe(rule.recipe_name, policy, recipes)
        self.select_spice(star, policy)
        state = self._wait_production_ready(rule, star, policy, allow_disabled=True)
        self.clear_production_slots()
        self.goto_page(PageKind.ENHANCE)
        return state.button == ButtonKind.READY

    def _submit_production_once(self, rule, star, policy, timeout=SUBMISSION_TIMEOUT, prepared=False):
        """提交一张并等待请求处理；不逐张读配方数字，产量及资源在轮末实扫结算。

        请求框未捕获时观察最多500ms再接受合法制作台；不盲目连点。
        数量仅作批内保守预算，疑似耗尽结束本批；10秒未知提交仍走刷新/重建。
        """
        if not prepared:
            self._wait_production_ready(rule, star, policy)
        if timeout <= 0:
            raise ValueError("等待时间必须大于0")
        timeout = min(timeout, SUBMISSION_TIMEOUT)
        expected_recipe = self._selected_recipe[2]
        self.save_workbench_evidence("craft_before", self._observation(PageKind.PRODUCE))
        self._commit_click(285, 422)
        submitted_at = time.monotonic()
        deadline = time.monotonic() + timeout
        processing_seen, disabled_count = False, 0
        while time.monotonic() < deadline:
            self._check_running()
            time.sleep(POLL_INTERVAL)
            if time.monotonic() >= deadline:
                break
            image = self._capture()
            if time.monotonic() >= deadline:
                break
            popup = self.vision.detect_popup(image)
            if popup == PopupKind.PROCESSING:
                processing_seen = True
                disabled_count = 0
                continue
            if popup != PopupKind.NONE:
                self.save_workbench_evidence("craft_popup", image, force=True)
                self.stop_event.set()
                raise RuntimeStopped(f"[强卡测试] [制作] 出现{popup}，不自动确认或重新制作")
            if self.vision.detect_page(image) == PageKind.UNKNOWN:
                disabled_count = 0
                continue
            self._require_page(image, PageKind.PRODUCE)
            after = self.vision.production_state(image)
            recipe_valid = after.recipe.empty or (after.recipe.name, after.recipe.bound) == (expected_recipe.name, expected_recipe.bound)
            spice_valid = (after.spice.empty if star == 0 else after.spice.empty or
                           (after.spice.name == next(name for name, level in SPICE_LEVELS.items() if level == star) and
                            binding_allowed(policy, after.spice.bound, "spice")))
            if not recipe_valid or not spice_valid:
                disabled_count = 0
                if (not after.recipe.empty and (after.recipe.name is None or type(after.recipe.bound) is not bool) or
                        not after.spice.empty and (after.spice.name is None or type(after.spice.bound) is not bool)):
                    continue
                self.save_workbench_evidence("craft_rejected", image, force=True)
                raise RecognitionError("[强卡测试] [制作] 请求结束后配方或香料身份变化，不继续提交")
            disabled_count = disabled_count + 1 if after.button == ButtonKind.DISABLED else 0
            if (processing_seen or time.monotonic() - submitted_at >= .5) and (
                    after.button == ButtonKind.READY or disabled_count >= DISABLED_CHECKS):
                time.sleep(RESULT_SETTLE_DELAY)
                self._check_running()
                self.save_workbench_evidence("craft_acknowledged", image)
                self._production_observation = (image, after)
                self.last_inventory = None
                # 历史字段沿用：此处只表示已结束等待的提交数，绝不发布为实际产量。
                self._recipe_confirmed = getattr(self, "_recipe_confirmed", 0) + 1
                return after
        self.save_workbench_evidence("craft_timeout", force=True)
        if self.auto_recover_timeouts:
            raise SubmissionTimedOut("制作", timeout)
        self.stop_event.set()
        raise RuntimeStopped("[强卡测试] [制作] 单次制作未确认结果，已停止；禁止再次点击，需重新核对背包")

    def craft_batch(self, rule, star, requested, policy, plan=None, rules=None):
        """制作同一种同星级卡，并以完整背包差异确认实际产量，返回所有最新库存。

        传入方案时检查用卡、目标保护和两模式共用配额；不传方案仅供显式单步诊断。
        逐张确认配方/香料变化，最后复核真实产物；没有循环调度、自动换配方或开卡包。
        """
        check_policy(policy)
        if type(star) is not int or not 0 <= star <= 9 or type(requested) is not int or requested < 1:
            raise ValueError("直接制作需要0～9星和正整数需求")
        # 显式单步诊断没有方案时也不能绕过仅绑定的0星好卡限制，必须在取卡/切页之前拒绝。
        if policy == "bound_only" and rule.quality == "good" and star == 0:
            raise RecognitionError("[强卡测试] [制作] 仅绑定模式不制造0星好卡；请使用绑定香料制作至少1星好卡")
        if self.inventory_cache is not None:
            return self._craft_batch_cached(rule, star, requested, policy, plan, rules)
        self.goto_page(PageKind.ENHANCE)
        if any(card.kind != CellKind.EMPTY for card in self.read_slots()):
            raise RecognitionError("[强卡测试] [制作] 开始前四卡槽须为空，不能把槽内卡当作产物减少")
        if not self.read_clover().empty:
            raise RecognitionError("[强卡测试] [制作] 开始前需取回四叶草，避免切页后遗留")
        before_rows = self.scan_cards()
        # 核对完整物理布局；未知卡不使用，但仍占格并在后续重排中保留。
        compare_card_inventory(before_rows, before_rows)
        if plan is not None:
            validate_crafting(plan, before_rows, rule, star, policy, rules)
        _, free = backpack_space(before_rows)
        cards = [card for row in before_rows for card in row.cells if card.kind == CellKind.CARD]
        target_star = next((card.star for card in cards if plan is not None and card.precise_name == plan.get("target_card")), None)
        usable = [card for card in cards if card.precise_name != plan.get("target_card") and not card_scope_reason(plan, card, rules, target_star)] if plan is not None else [
            card for card in cards if card.precise_name.endswith("-0") and card.star is not None and
            card.precise_name[:-2] == rule.name and binding_allowed(policy, card.bound, "side", card.star)]
        star_stock = sum(card.star == star and (plan is None or rules[card.precise_name[:-2]].quality == rule.quality) for card in usable)
        self.clear_production_slots()
        recipes_before = self.scan_recipes()
        spices_before = self.scan_item_bar("spice")
        self.select_recipe(rule.recipe_name, policy, recipes_before)
        self.select_spice(star, policy)
        self._wait_production_ready(rule, star, policy)
        recipe_count = self._selected_recipe[2].count
        spice_count = None if star == 0 else self._selected_bar_item[2].count
        produced_bound = self._selected_recipe[2].bound or (star > 0 and self._selected_bar_item[2].bound)
        permitted = batch_limit(requested, free, star_stock, len(usable), recipe_count,
                                spice_count,
                                plan["mode"] if plan is not None else "material_rotation")
        if permitted == 0:
            raise RecognitionError("[强卡测试] [制作] 空位、配方、香料或素材数量配额不足，不点击制作")
        attempted = 0
        for _ in range(permitted):
            control = getattr(self, "run_control", None)
            if control is not None and control.requested.is_set():
                break
            try:
                self._submit_production_once(rule, star, policy)
            except SubmissionTimedOut:
                raise
            except RuntimeStopped:
                # 提交前的中止没有新消费；已有消费仍须走下面的取回和实物复核。
                if control is None or not control.requested.is_set() or self.stop_event.is_set() or not attempted:
                    raise
                break
            attempted += 1
            # 材料已不够或配方/香料槽耗尽时收尾复核，不偷偷换配方，更不再连点。
            if self.read_production().button != ButtonKind.READY:
                break
        self.clear_production_slots()
        recipes_after = self.scan_recipes()
        spices_after = self.scan_item_bar("spice")
        after_rows = self.scan_cards()
        difference = compare_card_inventory(before_rows, after_rows)
        actual = sum(value.count for value in difference.added if value.precise_name == rule.name + "-0" and value.star == star)
        if difference.removed or any(value.precise_name != rule.name + "-0" or value.star != star or
                                     value.bound != produced_bound or not binding_allowed(policy, value.bound, "side", star)
                                     for value in difference.added) or actual > attempted:
            self.stop_event.set()
            raise RuntimeStopped("[强卡测试] [制作复核] 出现非预期背包变化或产物绑定不合规，不继续下一步")
        recipe_difference = compare_item_inventory(recipes_before, recipes_after, (rule.recipe_name,))
        spice_name = next((name for name, level in SPICE_LEVELS.items() if level == star), None)
        spice_difference = compare_item_inventory(spices_before, spices_after, (spice_name,) if spice_name else SPICE_LEVELS)
        # 数量以新扫描为准；生产次数和背包产量不一致也保留真实结果，不倒推改写库存。
        if (recipe_difference.added or spice_difference.added or
                sum(value.count for value in recipe_difference.removed) > attempted or
                sum(value.count for value in spice_difference.removed) > (attempted * 5 if star else 0) or
                any(value.bound != self._selected_recipe[2].bound for value in recipe_difference.removed) or
                (star and any(value.bound != self._selected_bar_item[2].bound for value in spice_difference.removed))):
            self.stop_event.set()
            raise RuntimeStopped("[强卡测试] [制作复核] 配方或香料发生超额/非预期增减，已停止")
        self.save_workbench_evidence("craft_inventory_verified")
        warnings = []
        if actual != attempted:
            warnings.append(f"尝试制作{attempted}张，实际新增{actual}张")
        if sum(value.count for value in recipe_difference.removed) != actual:
            warnings.append("实际配方扣减与新增卡片数量不一致")
        if sum(value.count for value in spice_difference.removed) != (actual * 5 if star else 0):
            warnings.append("实际香料扣减与新增卡片数量不一致")
        if warnings:
            # 保留实物结果供统计和人工复核，但禁止外层拿这个结果继续盲目补卡。
            self.stop_event.set()
        return CraftResult(requested, permitted, attempted, actual, difference, recipes_before, recipes_after,
                           spices_before, spices_after, after_rows, recipe_difference, spice_difference, before_rows, tuple(warnings))

    def prepare_enhancement(self, plan, selected, rules, current_main_name=None):
        """用账本校验组合并局部确认实物，逐张放置；未建账的独立诊断才重扫。"""
        from function.card_enhancer.ui.plan_store import validate_plan

        validate_plan(plan)
        if not 2 <= len(selected) <= 4 or selected[0].card.star is None or not 0 <= selected[0].card.star < plan["enhancement_limit"]:
            raise RecognitionError("[强卡测试] [准备强化] 需要未达上限的主卡和1～3张副卡")
        self.goto_page(PageKind.ENHANCE)
        retained = getattr(self, "_retained_main", None)
        fields = lambda card: (card.kind, card.precise_name, card.star, card.bound)
        reuse_main = (retained is not None and (retained[0].row, retained[0].column) ==
                      (selected[0].row, selected[0].column) and fields(retained[0].card) == fields(selected[0].card))
        if retained is not None and not reuse_main:
            self.release_retained_main()
        slots = self.read_slots()
        if (reuse_main and (fields(slots[0]) != fields(selected[0].card) or any(card.kind != CellKind.EMPTY for card in slots[1:])) or
                not reuse_main and any(card.kind != CellKind.EMPTY for card in slots)):
            def matching_initial(image):
                observed = self.vision.recognize_slots(image)
                if reuse_main:
                    return observed if fields(observed[0]) == fields(selected[0].card) and all(
                        card.kind == CellKind.EMPTY for card in observed[1:]) else None
                return observed if all(card.kind == CellKind.EMPTY for card in observed) else None

            slots = self._wait_visual(matching_initial, page=PageKind.ENHANCE, timeout=PLACEMENT_TIMEOUT,
                                      message="[强卡测试] [主卡留槽] 主卡与已确认实物不符或副卡槽未清空" if reuse_main else
                                      "[强卡测试] [准备强化] 四卡槽须为空")
        self.select_clover(0, plan["binding_policy"])
        self._placement_slots = slots
        rows = self.inventory_cache.cards if self.inventory_cache is not None else self.scan_cards()
        compare_card_inventory(rows, rows)
        empty = selected[0].card.__class__(CellKind.EMPTY) if selected else None
        expected_slots = tuple(value.card for value in selected) + (empty,) * (4 - len(selected))
        level = plan["stages"][selected[0].card.star]["clover_level"]
        clover_items = (self.inventory_cache.clovers if self.inventory_cache is not None else self.scan_clovers()) if level else ()
        clover = choose_clover(clover_items, level, plan) if level else ItemInfo(None, None, None, True)
        validate_enhancement(plan, rows, selected, expected_slots, clover, rules, current_main_name,
                             clover_items=clover_items)
        for index, value in enumerate(selected):
            if index == 0 and reuse_main:
                continue
            self.place_card(value.row, value.column, index, value.card, tuple(card.row for card in selected[index + 1:]))
        # 只锁定本次选中的草堆，不放宽其他材料的绑定策略。
        self.select_clover(level, "unbound_only" if clover.bound is False else plan["binding_policy"])

        def observe(image):
            slots = self.vision.recognize_slots(image)
            actual_clover = self.vision.recognize_item_slot(image, "clover")
            if (tuple(map(fields, slots)) == tuple(map(fields, expected_slots)) and
                    (actual_clover.empty if clover.empty else
                     (actual_clover.name, actual_clover.bound) == (clover.name, clover.bound))):
                return image
            return None

        image = self._wait_visual(observe, page=PageKind.ENHANCE, timeout=PLACEMENT_TIMEOUT,
                                  message="[强卡测试] [准备强化] 四槽或四叶草未与本次组合一致")
        actual_slots = self.vision.recognize_slots(image)
        check = validate_enhancement(plan, rows, selected, actual_slots,
                                     self.vision.recognize_item_slot(image, "clover"), rules, current_main_name,
                                     clover_items=clover_items)
        self._placement_slots = None
        self._prepared_clovers = clover_items
        self._prepared_inventory = rows
        return rows, check

    def submit_checked_enhancement(self, plan, rows, selected, rules, current_main_name=None, timeout=SUBMISSION_TIMEOUT):
        """提交前读取新的四槽和草槽，只确认本组合预测的绑定提示，并核验结果绑定。"""
        if getattr(self, "_prepared_inventory", None) is not rows:
            raise RecognitionError("[强卡测试] [提交] 必须先通过完整准备流程，不能使用任意旧背包记录")
        image = self._observation(PageKind.ENHANCE)
        self._require_page(image, PageKind.ENHANCE)
        check = validate_enhancement(plan, rows, selected, self.vision.recognize_slots(image),
                                     self.vision.recognize_item_slot(image, "clover"), rules, current_main_name,
                                     clover_items=getattr(self, "_prepared_clovers", None))
        self.save_workbench_evidence("enhancement_checked", image)
        self._prepared_inventory = None
        return self.submit_enhancement_once(timeout, check.expected_popup != PopupKind.NONE, check=check)

    def enhance_once(self, plan, selected, rules, current_main_name=None, timeout=SUBMISSION_TIMEOUT):
        """准备→提交一次→结果稳定→更新账本；默认取回，B循环可保留已确认主卡。

        超时或未知提示会原地中止，禁止收尾点击；成功/失败均按实际星级和绑定记录。
        未建账的单步诊断保留卡片和草的前后复扫；已建账时按结果更新，统计CSV消费同一结果。
        """
        if self.inventory_cache is not None:
            return self._enhance_once_cached(plan, selected, rules, current_main_name, timeout)
        self.goto_page(PageKind.ENHANCE)
        if any(card.kind != CellKind.EMPTY for card in self.read_slots()):
            raise RecognitionError("[强卡测试] [单次强化] 开始时卡槽须为空")
        self.select_clover(0, plan["binding_policy"])
        clovers_before = self.scan_clovers()
        rows, check = self.prepare_enhancement(plan, selected, rules, current_main_name)
        after = self.submit_checked_enhancement(plan, rows, selected, rules, current_main_name, timeout)
        self.save_workbench_evidence("enhancement_result", self._last_enhancement_result_image)
        self.take_back_cards(confirmed_result=after)
        self.select_clover(0, plan["binding_policy"])
        clovers_after = self.scan_clovers()
        inventory_after = self.scan_cards()
        difference = compare_card_inventory(rows, inventory_after)
        grass_difference = compare_item_inventory(clovers_before, clovers_after, CLOVER_NAMES.values())
        before_main, after_main = selected[0].card, after[0]
        key = lambda card: (card.precise_name, card.star, card.bound)
        available = Counter(key(value.card) for value in selected)
        if (any((value.precise_name, value.star, value.bound) != key(after_main) or value.count > 1 for value in difference.added) or
                any(value.count > available[(value.precise_name, value.star, value.bound)] for value in difference.removed) or
                grass_difference.added or sum(value.count for value in grass_difference.removed) > (0 if check.clover.empty else 1) or
                any((value.name, value.bound) != (check.clover.name, check.clover.bound) for value in grass_difference.removed)):
            self.stop_event.set()
            raise RuntimeStopped("[强卡测试] [强化复核] 非本次用卡或四叶草出现异常变化，已停止")
        warnings = []
        if difference.after_count != difference.before_count - len(selected) + 1:
            warnings.append("实际副卡消耗数量与放入数量不一致")
        if sum(value.count for value in grass_difference.removed) != (0 if check.clover.empty else 1):
            warnings.append("实际四叶草扣减与本次使用数量不一致")
        if warnings:
            self.stop_event.set()
        return EnhancementResult(before_main, after_main, after_main.star == before_main.star + 1,
                                 difference, grass_difference, rows, inventory_after, tuple(warnings), clovers_after)

    def _craft_batch_cached(self, rule, star, requested, policy, plan, rules):
        """每批仅在制造后重扫卡片；依实际产量扣配方及香料，不扫描所有原材料。

        换配方/香料时仍检查槽内身份；批内不重复完整条件探测，不预估最多30张。
        灰按钮只有在配方及香料余量仍足够时才标为素材不足，未知按钮不得据此轮换。
        """
        cache = self.inventory_cache
        before_rows, recipes_before, spices_before = cache.cards, cache.recipes, cache.spices
        self._check_crafting_start()
        if plan is not None:
            validate_crafting(plan, before_rows, rule, star, policy, rules)
        _, free = backpack_space(before_rows)
        cards = [card for row in before_rows for card in row.cells if card.kind == CellKind.CARD]
        target_star = next((card.star for card in cards if plan is not None and card.precise_name == plan.get("target_card")), None)
        usable = [card for card in cards if card.precise_name != plan.get("target_card") and not card_scope_reason(plan, card, rules, target_star)] if plan is not None else [
            card for card in cards if card.precise_name.endswith("-0") and
            card.precise_name[:-2] == rule.name and binding_allowed(policy, card.bound, "side", card.star)]
        star_stock = sum(card.star == star and (plan is None or rules[card.precise_name[:-2]].quality == rule.quality) for card in usable)
        self.clear_production_slots()
        self.select_recipe(rule.recipe_name, policy, recipes_before)
        self.select_spice(star, policy)
        recipe = self._selected_recipe[2]
        spice = self._selected_bar_item[2] if star else None
        produced_bound = recipe.bound or (spice is not None and spice.bound)
        permitted = batch_limit(requested, free, star_stock, len(usable), recipe.count,
                                spice.count if spice is not None else None,
                                plan["mode"] if plan is not None else "material_rotation")
        if not permitted:
            raise RecognitionError("[强卡测试] [制作] 当前需求、空位或选中堆叠余量不足")
        state = self._wait_production_ready(rule, star, policy, allow_disabled=True)
        attempted = 0
        disabled = state.button == ButtonKind.DISABLED
        for _ in range(permitted if not disabled else 0):
            control = getattr(self, "run_control", None)
            if control is not None and control.requested.is_set():
                break
            try:
                state = self._submit_production_once(rule, star, policy, prepared=True)
            except SubmissionTimedOut:
                raise
            except RuntimeStopped:
                if control is None or not control.requested.is_set() or self.stop_event.is_set() or not attempted:
                    raise
                break
            attempted += 1
            if state.button == ButtonKind.DISABLED:
                disabled = True
                break
            if state.button == ButtonKind.UNKNOWN:
                raise RecognitionError("[强卡测试] [制作] 制卡后按钮未知，不当作材料不足")
            if state.recipe.empty or (star > 0 and state.spice.empty):
                break
        self.clear_production_slots()
        # 初始即灰且无提交无需再全扫；只要发出了制作，就用真实新增数量结算。
        after_rows = self.scan_cards() if attempted or self._cards_need_rescan else before_rows
        difference = compare_card_inventory(before_rows, after_rows)
        actual = sum(value.count for value in difference.added)
        if difference.after_count - difference.before_count != actual or difference.removed or any(value.precise_name != rule.name + "-0" or value.star != star or
                                     value.bound != produced_bound for value in difference.added):
            self.stop_event.set()
            raise RuntimeStopped("[强卡测试] [制作复核] 新增卡面、星级或绑定异常，不继续扣账")
        cache.crafted(after_rows, recipe, spice, actual)
        recipe_difference = compare_item_inventory(recipes_before, cache.recipes, (recipe.name,))
        spice_difference = compare_item_inventory(spices_before, cache.spices, (spice.name,) if spice else ())
        remaining_recipe = recipe.count - actual
        remaining_spice = None if spice is None else spice.count - actual * 5
        _, after_free = backpack_space(after_rows)
        material_shortage = (disabled and after_free > 0 and remaining_recipe > 0 and
                             (remaining_spice is None or remaining_spice >= 5))
        if attempted and not actual and not material_shortage:
            self._unconfirmed_craft_round()
        self._publish_inventory_cache(craft=True)
        self.save_workbench_evidence("craft_inventory_verified")
        return CraftResult(requested, permitted, attempted, actual, difference, recipes_before, cache.recipes,
                           spices_before, cache.spices, after_rows, recipe_difference, spice_difference,
                           before_rows, (), material_shortage)

    def _unconfirmed_craft_round(self):
        """整轮零产可能是吞操作或库存延迟。刷新核实前禁止重发，独立诊断保留现场。"""
        message = "[强卡测试] [制作复核] 已提交制作但整轮没有新增卡片，未重复提交"
        if self.auto_recover_timeouts:
            raise SubmissionUnconfirmed("制作", message)
        self.stop_event.set()
        raise RuntimeStopped(message)

    def _enhance_once_cached(self, plan, selected, rules, current_main_name, timeout):
        """仅观察一次已提交强化的工作台结果；按物理位置更新卡片并扣一份实际所选草。"""
        cache = self.inventory_cache
        clovers_before = cache.clovers
        rows, check = self.prepare_enhancement(plan, selected, rules, current_main_name)
        level = plan["stages"][selected[0].card.star]["clover_level"]
        clover = choose_clover(cache.clovers, level, plan) if level else None
        after = self.submit_checked_enhancement(plan, rows, selected, rules, current_main_name, timeout)
        self.save_workbench_evidence("enhancement_result", self._last_enhancement_result_image)
        if not getattr(self, "retain_main_for_run", False):
            self.take_back_cards(confirmed_result=after)
        self.select_clover(0, plan["binding_policy"])
        cache.enhanced(selected, after[0], clover)
        if getattr(self, "retain_main_for_run", False):
            # 账本含槽内主卡；删除其前面的副卡会改变逻辑格位，不能按同名同星重新查找。
            self._retained_main = (enhanced_main_selection(rows, selected, after[0]), after)
        difference = compare_card_inventory(rows, cache.cards)
        grass_difference = compare_item_inventory(clovers_before, cache.clovers, CLOVER_NAMES.values())
        self.last_inventory = cache.cards
        self._publish_inventory_cache(selected=selected)
        return EnhancementResult(selected[0].card, after[0], after[0].star == selected[0].card.star + 1,
                                 difference, grass_difference, rows, cache.cards, (), cache.clovers)
