"""合成屋外开包、重新进屋实扫；仅调用FAA消耗品模块，不读取奖励卡。"""

from collections import Counter
from dataclasses import dataclass

from function.card_enhancer.runtime.card_packs import PACK_NAMES
from function.card_enhancer.runtime.pack_viewport import FixedPackViewport
from function.card_enhancer.runtime.models import PageKind, RecognitionError
from function.card_enhancer.runtime.policy import MAX_USABLE_STOCK, backpack_space
from function.card_enhancer.runtime.reconciliation import compare_card_inventory, compare_item_inventory


@dataclass(frozen=True)
class PackResult:
    actual: int
    inventory_after: tuple
    packs_after: tuple
    rewards: int | None = None
    unavailable_stars: tuple = ()


class PackRuntimeMixin:
    """按奖励窗记录卡包消耗，按回屋后的背包实物继续强化。"""

    def _use_pack_module(self, targets, maximum, *, scan_only=False, limits=None):
        from function.core.faa.faa_core import FAABase
        from function.core.faa.faa_action_interface_jump import FAAActionInterfaceJump
        faa = self.transport.faa
        # 独立强卡器的轻量FAA上下文也调用原导航方法，不复制背包入口/退出坐标。
        if not callable(getattr(faa, "action_bottom_menu", None)):
            faa.action_bottom_menu = lambda mode: FAAActionInterfaceJump.action_bottom_menu(faa, mode)
        if not callable(getattr(faa, "action_exit", None)):
            faa.action_exit = lambda mode, **kwargs: FAAActionInterfaceJump.action_exit(faa, mode, **kwargs)
        if not callable(getattr(faa, "print_error", None)):
            faa.print_error = faa.print_warning
        if not callable(getattr(faa, "action_receive_quest_rewards", None)):
            def reject_rewards(*_args, **_kwargs):
                raise RecognitionError("[开卡包] 普通退出不应调用任务领奖")
            faa.action_receive_quest_rewards = reject_rewards
        scanner = getattr(self, "_pack_scanner", None)
        key = (faa.handle, faa.handle_360)
        if scanner is None or scanner.window_key != key:
            scanner = FixedPackViewport(self.transport, self.vision, self.run_control)
            self._pack_scanner = scanner
        remaining = dict(limits or {})

        def locate(faa, names):
            """每档独立限次；同一轮共享总次数，不能让一个星级吃掉其他星级预算。"""
            active = tuple(name for name in names if not limits or remaining[name] > 0)
            return scanner.locate_cached(faa, active) if active else None

        def confirm(faa, names, point):
            """奖励已关闭，更新该堆数量并扣除此档额度。"""
            used_name = scanner.selected[1].name
            if not scanner.confirm_cached_use(faa, names, point):
                return False
            if limits:
                remaining[used_name] -= 1
            return True

        items = {name: 0 if scan_only else (limits[name] if limits else maximum) for name in targets}
        return FAABase.use_bag_consumables(faa, items=items,
                                            scan_only=scan_only, inventory_reader=scanner.scan,
                                            item_locator=locate, use_checker=confirm,
                                            control=self.run_control, inventory_sorter=scanner.sort,
                                            use_ready=scanner.use_ready)

    def leave_house(self, policy):
        """取回槽内物品并确认回到主页，供开包或交给下一事项。"""
        self.release_retained_main()
        self.select_clover(0, policy)
        self.clear_production_slots()
        self.goto_page(PageKind.ENHANCE)
        self._click(913, 40)
        self._wait_startup_state(lambda image: not self.vision.detect_house(image) and
                                self.vision.house_entry_visible(image), "关闭合成屋后未确认游戏主页", 5)

    def _leave_house_for_packs(self, policy):
        self.leave_house(policy)
        self._pack_outside_house = True

    def scan_packs(self, policy):
        self._leave_house_for_packs(policy)
        report = self._use_pack_module(PACK_NAMES.values(), 0, scan_only=True)
        self.prepare_house_for_run(preserve_card_layout=True)
        self._pack_outside_house = False
        # 退出合成屋会重排卡片，即使只扫描卡包也必须重新建立卡片位置。
        return report.after, self.scan_cards()

    def open_pack_batch(self, action, policy):
        """单档兼容入口；多档同轮由open_pack_round一次出入并核算。"""
        return self.open_pack_round((action,), policy)

    def open_pack_round(self, actions, policy):
        """执行同一批次的多档开包需求，批末只重进一次、实扫一次卡片背包。"""
        cache = self.inventory_cache
        if (cache is None or policy != "bound_only" or
                not actions or any(type(action.star) is not int or action.star not in PACK_NAMES or
                                   type(action.count) is not int or not 1 <= action.count <= MAX_USABLE_STOCK
                                   for action in actions)):
            raise RecognitionError("[开卡包] 缺少完整账本或调用不合规")
        requested = Counter()
        for action in actions:
            requested[action.star] += action.count
        if sum(requested.values()) > MAX_USABLE_STOCK:
            raise RecognitionError("[开卡包] 合计超过单轮最大新增额度，未使用卡包")
        before = cache.cards
        if backpack_space(before)[1] < sum(requested.values()):
            raise RecognitionError("[开卡包] 空位不足，未使用卡包")
        self._leave_house_for_packs(policy)
        limits = {PACK_NAMES[star]: count for star, count in requested.items()}
        report = self._use_pack_module(tuple(limits), sum(limits.values()), limits=limits)
        if report.blocked:
            raise RecognitionError("[开卡包] 连续3次物品数量未减少，道具栏可能已满；已放弃继续使用")
        difference = compare_item_inventory(report.before, report.after, limits)
        spent = Counter()
        for item in difference.removed:
            if item.bound is not True:
                raise RecognitionError("[开卡包] 不绑道具意外扣减，停止复核")
            spent[next(star for star, name in PACK_NAMES.items() if name == item.name)] += item.count
        actual = sum(item.count for item in difference.removed)
        confirmed = report.submitted if report.completed is None else report.completed
        if difference.added or any(count > requested[star] for star, count in spent.items()) or actual != confirmed:
            raise RecognitionError("[开卡包] 实际扣减异常，不继续开包或制作")
        self.prepare_house_for_run(preserve_card_layout=True)
        self._pack_outside_house = False
        rows = self.scan_cards()
        changes = compare_card_inventory(before, rows)
        known_added = sum(item.count for item in changes.added)
        added_stars = Counter()
        for item in changes.added:
            added_stars[item.star] += item.count
        added = changes.after_count - changes.before_count
        if (backpack_space(before)[0] != backpack_space(rows)[0] or changes.removed or
                not 0 <= added <= report.submitted or known_added > added or
                any(item.bound is not True for item in changes.added) or
                any(count > requested[star] for star, count in added_stars.items())):
            raise RecognitionError("[开卡包] 新增数量、星级或绑定不符合一包一张规则，停止复核")
        # 包内新增未知卡仍占空间、灰显忽略；不能因为资源未更新就重复开包。
        self.initialize_inventory_cache(rows, cache.recipes, cache.spices, cache.clovers)
        unavailable = tuple(star for star in requested if PACK_NAMES[star] in report.visited_names) if not added else ()
        return PackResult(added, rows, report.after, confirmed, unavailable)
